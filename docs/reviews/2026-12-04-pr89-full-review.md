# PR #89 full pre-merge review

Reviewed `origin/drain/1120-diff-generative...4e45d19c` as one change (68 commits, 56 files): the compare-and-review stack from GET `/compare` through draft intake, decisions, apply, AI origin, the ledger-revision cache, the serializer fast path, the review tree, and POST `/compare/revise`. Three reviewers read the diff independently (security and authorization, data integrity and concurrency, correctness), and each finding below was traced in the code before it was fixed. The earlier piecemeal review is `docs/reviews/2026-12-04-compare-stack-review.md`; this report does not repeat what it fixed.

**Verdict** · No P1 found. Seven P2 defects found and fixed here, with tests. No unfixed P1 or P2 remains. Merge into the stream branch. A production rollout still has to pass the checks in the last section.

## P2 findings, all fixed

| Finding | Failure | Fix |
| --- | --- | --- |
| Draft body limit buffered the upload before authentication — `ontokit/core/middleware.py` | FastAPI parses the form before it resolves the auth dependency, and the limit middleware held the whole body (up to 50 MiB, then a second copy) in memory first. Twenty anonymous connections to any project UUID held about 2 GiB before the first 401. | The draft limit now counts the body as the application reads it and holds no copy. Past the limit the application sees a disconnect and the client gets 413. `22ea245a` |
| RDF/XML internal entities expand a hundredfold — `parse_review_graph` | The XML parser fetches nothing external and refuses nested bombs, but allows 100x expansion of a plain internal entity. A 50 MiB upload could become several GiB of literal text; the size checks ran on the raw bytes and on the output. | Entity declarations are scanned before parsing. Namespace entities (common in OWL files) stay allowed while declared expansion fits the 50 MiB source limit; nested, parameter, and external declarations and non-UTF-8 XML are refused with 422. `22ea245a` |
| Signed-out readers shared the reviewers' compute slots — `_comparison` | On a public project, an anonymous client could request many distinct commit pairs. Each parses two ontologies in one of two process-wide slots with an unbounded queue; decisions, apply, and revise wait behind them. | Signed-out callers compute in one separate slot with at most four waiters, then get 503 with `Retry-After`. Signed-in callers keep the original two slots. `a612b6b2` |
| Lock-order inversion between the translation writer and reviewers — `translation_service.apply_results`, migration `b3d5f7a9c1e3` | The new ledger trigger locks one revision row per project. Every review writer takes the branch advisory lock and then writes the ledger; the translation writer wrote its records first and took the branch lock second. A decision on the same branch deadlocked against it, and PostgreSQL aborted one side. | Translation records join the session only after the branch lock is held. A unit test pins the order. `a612b6b2` |
| Apply refresh stuck at 409 after an interrupted write — `apply_accepted_changes` | Refreshing an open review pull request commits to the review branch and then stores the new commit in the receipt. A process death or request cancellation between the two left the branch ahead of the receipt; every later apply failed the head check until someone closed the pull request. | Before a refresh, apply recognizes one stray commit whose parent is the recorded head and whose message is the apply message for the same head ref, and moves the branch back. Any other commit (a person's edit) still returns 409 and is kept. Integration test added. `f8434f81` |
| Cancellation skipped compensation — apply, draft intake, revise | The compensation blocks caught `Exception`, so a client disconnect or shutdown (`CancelledError`) left a draft branch without its proposal ledger (statements then read as human-authored), or a revised head without its ledger row. | All three compensate on cancellation too, then re-raise. `f8434f81` |
| The auth-bypass smoke server could serve a deployment — `scripts/compare_review_smoke_server.py` | The script replaced the auth dependencies at import time, so `uvicorn scripts.compare_review_smoke_server:app --host 0.0.0.0` served the whole API with authentication off. | The bypass exists only inside `main()`; importing the module exposes no application. It requires `ONTOKIT_SMOKE_AUTH_BYPASS=1`, refuses when `APP_ENV` is not `development`, when a hosting marker is set, inside a container, or when the database or Redis host is not loopback, binds 127.0.0.1 with no option, and prints a banner. Both smoke scripts are in `.dockerignore` and excluded from the source distribution; the wheel packages `ontokit/` only, and both Dockerfiles copy scripts one named file at a time. `08977ce2` |

## P3 findings

Fixed here because the change was small:

- **Branch alias.** libgit2 collapses repeated slashes, so `head="/main"` resolved as `main` and passed the revise guard that compares names. The write failed later for an unrelated reason, after the paid model call. `resolve_review_ref` now refuses any name that does not round-trip. `22ea245a`
- **Truncated revise.** The prompt sent the first 8,000 characters of a literal and the answer replaced the whole literal. Revise now returns 422 `not_revisable` for a value the prompt cannot carry whole. `a612b6b2`
- **Upload file name in the commit message.** Reduced to one printable line of at most 100 characters. `22ea245a`
- **Parser errors in logs.** RDFLib messages quote the input; compare and draft now log the error type only. `22ea245a`
- **Migration lock timeout.** `a2c4e6f8b0d2` and `b3d5f7a9c1e3` now set their own 5-second `lock_timeout`, as `c0m1p2a3r4e5` already did. `a612b6b2`
- **Structured logs.** Apply and revise each log one `key=value` line per outcome (`compare_apply`, `compare_apply_failed`, `compare_apply_recovered`, `compare_revise`).

Open, listed for follow-up:

- **Draft intake has no idempotency key.** A client that times out and retries creates a second draft branch and a second quota charge. Nothing is corrupted. Derive the branch suffix from the base commit and the normalized content, or accept an `Idempotency-Key`.
- **A hard kill between a Git commit and the database commit** (not a cancellation) can still leave an orphan `draft/…` or `review/…` branch. New names are random, so a retry succeeds; the orphan stays until someone deletes it. A periodic reconciler would remove them.
- **A superseded mark stays historical if its content reappears.** The contract states this. A reviewer who restores the pre-revision text by hand cannot decide that item under the same pair of refs. Product decision.
- **Public projects expose reviewer comments and user IDs to signed-out readers.** The contract states this. Product decision.
- **Revise rate gate fails open when Redis is down**, as the generation route does; the database budget check stays closed. Draft intake fails closed.
- **Ambiguous database commit in apply.** If the commit lands but the acknowledgement is lost, the handler removes the branch under a stored pull request. Rare; check for the row in a fresh session before compensating.
- **Shared CPU admission.** Draft preparation and apply materialization run on the default thread pool outside the compute slots, with no time bound. Canonical labeling is roughly cubic for graphs with shared blank nodes.
- **Revision-row contention.** Every ledger writer for a project serializes on one row until commit. The generation ledger write gives up after 5 seconds and then reads as human-authored.
- **Model and migration drift.** `alembic check` reports that the `AIProposedStatement` model lacks the `ck_ai_statements_action` check constraint the migration creates. The database is the stricter side. (The same command reports many older, unrelated differences.)
- **Literal identity.** `"x"` and `"x"^^xsd:string` compare as different values; NFC and NFD forms of one label compare as a change whose two sides look identical. Both follow RDFLib term equality.
- **Tree cache** holds four entries by count, not bytes, with no single-flight. `purge_older_than` scans `ai_proposed_statements.created_at` without an index.
- **Anonymous-suggestion body limit** (older code, same base class) still buffers before parsing.

## Areas checked and found sound

- **Authorization.** All six write routes require an authenticated owner, admin, or editor; all five read routes go through the project visibility check before any cache lookup. Every decision, origin, and receipt query filters on `project_id`. Change IDs in writes must exist in the caller's comparison; batch and pull request IDs are never accepted from the client.
- **Ref injection.** User refs reach Git only as `refs/heads/<name>` lookups or hex object lookups. Traversal, reflog, range, and option-like names fail closed as 404. New branch names are built by the server and never overwrite an existing ref.
- **Cursors.** Unsigned, but bound to both commits, the filters, and the project; fuzzed offsets and shapes return 422, 409, or an empty page.
- **Revise.** Only the label, property IRI, language, and literal reach the model, JSON-encoded inside a delimited block. The answer must be exactly `{"value": string}`, at most 10,000 characters, valid for the datatype, and lands as an undecided AI proposal on a non-default branch. Role, rate, and budget are checked before the model call.
- **Apply concurrency.** Two applies of one pair serialize on the project allocation lock and the second returns the first's pull request. Lock order is allocation, then sorted branch locks, everywhere.
- **Ledger-revision cache.** Statement-level triggers cover INSERT, UPDATE, DELETE, and TRUNCATE on all four tables the page reads. The revision and the page data share one REPEATABLE READ snapshot.
- **Change-ID stability.** Probed with restrictions, a nested union list, an axiom annotation, typed and language-tagged literals, and multiple parents: the 13 change IDs are identical across the old serializer, the new fast path, a mix of both, and a second round trip. Re-serializing a file produces an empty diff and byte-identical output, so the fast path's one-time sibling reorder cannot change IDs or mark decisions stale.
- **Migrations.** Single head `c4e6a8b0d2f4`. The five new revisions add nullable columns and new tables only; no existing table is rewritten.

## Gates

Run on the reviewed head with disposable PostgreSQL 17 (pgvector) and Redis 7 containers on loopback ports.

| Gate | Result |
| --- | --- |
| `uv run ruff check ontokit/ tests/` | All checks passed |
| `bash scripts/typecheck.sh` | Success: no issues found in 215 source files |
| Unit suite (`tests/unit`) | 4,540 passed, 1 skipped |
| Integration suite (`tests/integration`) | 194 passed, 6 skipped |
| Migration cycle | `downgrade l0m1n2o3p4q5` ran 5 steps, `upgrade head` ran 5 steps and ended at `c4e6a8b0d2f4` |
| `gitleaks git` over the range | no leaks found |
| Machine-local paths in the diff | none |

A downgrade all the way to `base` stops at an older revision (`DROP INDEX CONCURRENTLY ix_suggestion_sessions_stale_anonymous` on an index that is absent). That revision predates this change.

## What a production deployment must check

1. **Run the migrations in a quiet window.** They take brief exclusive locks on `pull_requests`, `projects`, `translation_records`, and `llm_generated_entities`, and give up after 5 seconds; rerun if they do.
2. **Confirm the images.** `scripts/compare_review_smoke_server.py` must be absent from the built image, and `APP_ENV` must be `production` or `staging` in every deployed service.
3. **Size the workers for parsing.** One fresh comparison parses two files of up to 50 MiB. Each process admits two signed-in and one signed-out computation at a time; set the process memory limit and worker count for three concurrent parses plus the 128 MiB compare cache.
4. **Watch the logs** for `compare_apply_failed`, `compare_apply_recovered`, and PostgreSQL deadlock reports during the first days.
5. **Profile PostgreSQL with populated ledgers** at the intended scale (50,000 changes): page walks repeat decision loads and origin tagging.
6. **Decide the two product points** above (public comments, superseded marks) before public projects use review.
7. **Rate limiting.** The API installs no per-IP limiter; put the public read routes behind the edge proxy's limits.
