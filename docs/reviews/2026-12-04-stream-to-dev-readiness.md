# Stream to `dev` release readiness, 2026-12-04

Scope: branch `release/1120-stream-to-dev-1204` (stream `drain/1120-diff-generative` plus a merge of `origin/dev`, 118 stream commits, 2 dev commits absorbed) into `dev`.

**Do not merge: awaiting owner decisions.** See "Blocked on owner".

**Verdict: ready with conditions.** All gates pass on the merge result. The conditions are the owner decisions below and a quiet-window migration run.

## Merge

`git merge origin/dev` completed with no conflicts. Dev's two newer commits touched plans, one evidence file, and `tests/unit/test_typecheck_contract.py`; none overlap stream code.

## Gates (head of the merge commit before this document)

| Gate | Command | Result |
| --- | --- | --- |
| Lint, format, mypy, pyright | `box-run --max 8G -- bash scripts/ci-local.sh` | exit 0: ruff passed, 217 files formatted, mypy "no issues found in 216 source files", pyright 0 errors |
| Unit suite | `env -u GIT_REPOS_BASE_PATH box-run --max 8G -- uv run --locked python -m pytest tests/unit -q` | 4,559 passed, 1 skipped, exit 0 |
| Integration suite | `pytest tests/integration -q -rs` against disposable PostgreSQL 17 (pgvector) and Redis 7 containers on loopback ports, database at head | 194 passed, 6 skipped (`test_notification_sockets.py` needs a separate "B12" service pair), exit 0 |
| Migration cycle | see below | pass |
| Production image | `docker build -f Dockerfile.prod` | built; `/health` 200; smoke scripts absent |
| `gitleaks git --log-opts=origin/dev..HEAD` | 109 commits | no leaks found |
| Machine-local paths in the diff | `git diff origin/dev..HEAD` search for `/home/` | none |

## Migrations

Nine new revisions sit on dev's head `i7j8k9l0m1n2`. None exists on `main` or `dev`, so none has shipped. Single head: `c4e6a8b0d2f4`.

**Cycle.** A database built from `origin/dev`'s migrations (checked out in a scratch worktree, upgraded to `i7j8k9l0m1n2`) upgraded to `c4e6a8b0d2f4`, downgraded to `i7j8k9l0m1n2`, and upgraded again, on an empty schema and on the loaded one below. Each run ended at the single head.

**Timing on synthetic production-sized data.** Loaded at dev's schema: 5,000 projects, 1,000,000 `pull_requests`, 1,000,000 `translation_records`, 5,000,000 `entity_change_events` (2.35 GB with indexes). The columns carry short JSON and 40-character hashes, so real rows may run larger. Each revision ran as its own `alembic upgrade <rev>` under `box-run --max 8G`. A probe wrote to `entity_change_events`, `projects`, `pull_requests`, and `translation_records` about every 20 ms throughout.

| Revision | Work | Wall time (includes about 0.65 s process start) |
| --- | --- | --- |
| `j8k9l0m1n2o3` | 3 columns on `entity_change_events` (`origin` NOT NULL default `'human'`), concurrent index, `llm_generated_entities` table with FK to `projects` | 5.5 s |
| `k9l0m1n2o3p4` | `change_history_watermarks` table, concurrent index | 5.1 s |
| `77a67de3294e` | nullable `BIGINT` column plus volatile default on `entity_change_events` | 0.7 s |
| `l0m1n2o3p4q5` | concurrent covering index (628 MB) | 15.7 s |
| `c0m1p2a3r4e5` | `ai_proposed_statements` table and indexes | 0.7 s |
| `d1e2c3i4s5n6` | `compare_decisions` table | 0.7 s |
| `a2c4e6f8b0d2` | 4 nullable columns and a partial index on `pull_requests` | 1.1 s |
| `b3d5f7a9c1e3` | `compare_ledger_revisions`, trigger function, 16 statement triggers on 4 ledger tables | 0.7 s |
| `c4e6a8b0d2f4` | 2 nullable columns on `compare_decisions` | 0.7 s |
| Total, one `upgrade head` | | 23.8 s |
| Downgrade to `i7j8k9l0m1n2` | | 0.8 s |

Concurrent writes during the staged upgrade: about 4,900 operations; worst single-statement latency 37 ms for event inserts, 139 ms for project updates, 391 ms for pull request updates (during `a2c4e6f8b0d2`). No statement waited on a migration lock for longer than 0.4 s, and none failed because of a lock. (The probe's `translation_records` inserts failed on a unique constraint of the probe's own making and are excluded.)

**Lock analysis, from the migration code.**
- Adding `origin` NOT NULL with a constant default uses PostgreSQL's fast default (11 and later): no table rewrite. The `ACCESS EXCLUSIVE` lock lasts milliseconds.
- `77a67de3294e` adds a nullable column, then sets a volatile default afterward, which avoids a rewrite. Existing rows keep NULL.
- All three indexes on the 5 M-row table build `CONCURRENTLY` inside `autocommit_block()`. They block no writes but take 5 to 15 s here, longer under load. A failed build leaves an invalid index; each revision drops and rebuilds on rerun.
- The new tables reference `projects`, and `a2c4e6f8b0d2` and `b3d5f7a9c1e3` touch `pull_requests` and `translation_records`. Each takes a short exclusive or share-row-exclusive lock and sets `lock_timeout` to 5 s, so it fails fast and reruns instead of queueing behind a long transaction and stalling all writers.
- `b3d5f7a9c1e3` adds statement-level triggers. After the migration, every write to the four ledger tables updates one `compare_ledger_revisions` row per project. Writers to one project's ledgers serialize on that row until commit (see the earlier review, "Revision-row contention"). Translation writes now take the branch lock before ledger writes; a unit test pins that order.
- Nothing needs a fix. All nine revisions are new on this stream and unreleased, so editing them stays possible if the owner wants any change; none is needed.

**Operational window.** The measured upgrade holds no long write-blocking lock, so a hard maintenance window is unnecessary. Run it at low traffic anyway: the `lock_timeout` aborts mean a busy table can fail a step, and the concurrent builds add I/O. Production also lacks dev's own 26 migrations (`main` is at an older head), which this run did not time. Run that span once on a copy of production first.

## Production image

`docker build -f Dockerfile.prod` succeeded (about 5.5 min cold, 3.2 GB image). The container, started with `--network host` against the disposable services (this host's bridge forwarding is off) and `APP_ENV=production`, ran its entrypoint (alembic at head, no-op), reached "Startup complete", and answered `GET /health` with 200 `{"status":"healthy"}`.

- `scripts/` is absent from the image; only `entrypoint.sh` and `rewrap-pr-party-credentials` copy to `/usr/local/bin`. `compare_review_smoke_server.py` and `seed_compare_review_smoke.py` exist nowhere on the filesystem, and `import scripts.compare_review_smoke_server` raises `ModuleNotFoundError`. No `tests/` directory or `conftest.py` is in the image.
- `.dockerignore` lists both scripts as well; `pyproject.toml` excludes them from the sdist.
- OpenAPI in the image lists 12 new operations (below). Without a token, `POST /compare/revise`, `/compare/decisions/preview`, `PUT /compare/decisions`, `/compare/apply`, and `/drafts` returned 401. A 60 MB body to `/drafts` returned 413 before authentication.
- The image's `ontokit` MinIO check connected to a MinIO service listening on the host's default port, because the host had one; production settings point elsewhere. Containers, image, and databases created for this run were removed.
- The dev `Dockerfile` and `compose.yaml` mount the source tree for local work; a mounted checkout would include the scripts. That is local development only.

## Configuration and compatibility versus `dev`

**Settings.** One new setting: `LLM_GENERATED_ENTITY_RETENTION_DAYS` (integer, at least 1, default 365), read by the worker's purge of `llm_generated_entities`. No other environment variable, Settings field, or compose or Dockerfile change. The smoke server reads `ONTOKIT_SMOKE_AUTH_BYPASS` and `APP_ENV`, but ships in no image.

**Dependencies.** `pyproject.toml` and `uv.lock` are unchanged. The only edit is the sdist exclude for the smoke scripts. No license notes change.

**New endpoints** (all under `/api/v1/projects/{project_id}`):

| Route | Auth |
| --- | --- |
| `GET /compare`, `/compare/tree`, `/compare/locate`, `/compare/next` | optional user; project visibility check |
| `GET /compare/decisions` | optional user; project visibility check |
| `POST /compare/decisions/preview`, `PUT /compare/decisions`, `POST /compare/decisions/bulk` | required user; editor, admin, or owner |
| `POST /compare/apply`, `POST /compare/revise` | required user; editor, admin, or owner |
| `POST /drafts` | required user; editor, admin, or owner; daily AI allowance |
| `GET /analytics/changes`, `/analytics/changed-entities` | optional user; project visibility check |

**Changed behavior on existing routes** (all additive or stricter input, none removes a field):
- Analytics change events and feeds gain `origin`, `origin_model`, `origin_batch_id` fields.
- `POST` generation requests now reject `class_iri` over 2,000 characters, `branch` over 255, or NUL bytes with 422, and accept an optional `batch_id`. A client that sent longer values now gets 422.
- `save_source_content` no longer loads the old graph from cache; it diffs the exact parent revision and records history in the same transaction, then queues reconciliation if the watermark has a gap. The response is unchanged.
- A new body-size middleware rejects `POST` drafts above 50 MiB plus 64 KiB with 413.

**Graph route.** Neither `origin/main` nor `origin/dev` serves `/ontology/graph/{iri}`. The only route is `GET /ontology/classes/graph?class_iri=`, identical on `dev` and this branch, so the stream changes nothing here. Searching `ontokit-web` at `origin/main` and `origin/dev` finds no call to either graph path: the string `ontology/graph/` appears only in a planning document, and a later web commit builds the graph from class lookups "when the API serves no graph route". A production web build that calls the path gets 404 today, with or without this stream. **No compatibility route was added**: no verified caller exists and its response contract is unspecified. If the owner confirms a deployed build calls it, a thin alias to `get_ontology_class_graph` takes a few lines plus a test; say the word.

## Security pass on the diff versus `dev`

Fixed earlier in the stream (see `docs/reviews/2026-12-04-pr89-full-review.md`); re-checked here against the merged head.

- **Authorization.** All six write routes require an authenticated owner, admin, or editor; role is checked before the model call or any write. Read routes call the project visibility check before cache lookup. Cache keys include the project ID.
- **Input limits.** Filters are bounded lists (at most 50 values, 3 origins, 5 decisions); `comment` at most 4,000 characters; `change_ids` at most 500; draft `description` at most 20,000; branch and ref names at most 255 and NUL-free; the analytics cursor is capped at 4,096 characters. Draft bodies stream through a counting middleware that never buffers past 50 MiB. XML bomb and entity guards apply before RDF parsing (`guard_xml_entities`).
- **Public-project exposure (owner decision; behavior not changed).** On a public project, a signed-out reader of `GET /compare` and `GET /compare/decisions` receives, for each decided change: `comment` (reviewer free text, up to 4,000 characters), `user_id` (the identity-provider subject ID of the reviewer), `updated_at`, the decision, and any `edited_value`. `GET /analytics/changes` returns each author's `user_id` and `user_name`, and AI origin model names; dev's existing analytics routes already exposed authors the same way. No email address appears. Private projects deny callers without access (the project service raises 403 or 404).
- **Secrets.** No credential, token, or key in the diff (gitleaks clean). The generation ledger hides SQL parameters from logs. Parser errors log the error type only.
- **SSRF and path handling in git operations.** No new network fetch is added: compare and drafts read only the project's own bare repository. Ref names reach git only as `refs/heads/<name>` lookups or hex object IDs; `resolve_review_ref` rejects any name that does not round-trip (blocking `/main` aliasing). Upload file names are reduced to one printable line of at most 100 characters before they reach a commit message. The sdist and image exclude the auth-bypass smoke server, whose bypass exists only inside `main()` and refuses non-development, hosted, containerized, or non-loopback runs.
- **AI revise prompt-injection surface.** Only entity label (1,000 characters), property IRI (2,000), language, and the literal (at most 8,000 JSON-escaped characters) reach the model, JSON-encoded in one block under `harden_messages`. Over-long literals are refused with 422 before the model call. The reply must parse as exactly `{"value": string}`, nonempty, at most 10,000 characters, and valid for the datatype. It lands as an undecided AI proposal on a non-default branch, so an injected output needs a human accept. Residual: a malicious literal can steer the replacement text a reviewer sees (visible in the diff), and each call spends model budget. Rate gate fails open when Redis is down (database budget check stays closed); draft intake fails closed. Provider errors and timeouts return an error without changing branch or ledger.
- **Open items from the earlier review** that remain open: no idempotency key on draft intake; orphan `draft/` or `review/` branches after a hard kill; no per-IP rate limiter (use edge limits for the public read routes, since each cold comparison parses two files of up to 50 MiB); revision-row contention; tree cache sized by count.

## Rollout order

1. **Back up** the production database (snapshot) and note the current head.
2. **Migrate first, in a low-traffic window.** Run `alembic upgrade head` once from a single instance (entrypoint default; set `RUN_MIGRATIONS=0` on replicas). The new schema is additive, so the old API build keeps working against it. Rerun if a step aborts on `lock_timeout`; interrupted concurrent index builds clean themselves on rerun. Check no invalid indexes remain: `SELECT indexrelid::regclass FROM pg_index WHERE NOT indisvalid`.
3. **Deploy the API second.** The old web build is unaffected: every change to an existing route is additive or stricter input. Set `LLM_GENERATED_ENTITY_RETENTION_DAYS` only to override 365. Confirm `APP_ENV` is `production` or `staging` and the image holds no `scripts/` smoke files. Size worker memory for three concurrent parses (two signed-in slots, one signed-out) plus the 128 MiB compare cache.
4. **Deploy the web client last**, after the API serves `/compare` and `/drafts`.
5. **Watch** logs for `compare_apply_failed`, `compare_apply_recovered`, and PostgreSQL deadlock reports for several days.

**Rollback.** Web: redeploy the previous build. API: redeploy the previous image; it ignores the new columns and tables. Schema: `alembic downgrade i7j8k9l0m1n2` (0.8 s here) drops the stream's tables, columns, triggers, and indexes, and **destroys the compare decisions, AI proposal ledger, and change-origin data recorded since**. Prefer leaving the schema in place and rolling back the image alone. A downgrade past dev's head stops at an older revision that predates this stream (`DROP INDEX CONCURRENTLY` on an absent index); do not go below `i7j8k9l0m1n2`.

## Not proven

- Dev's own 26 migrations over production-sized data, and the full `main` to new head upgrade on a production copy.
- Real production row widths and write rates; the probe wrote about 50 operations per second against four tables.
- Behavior under the production proxy and edge limits, and multi-worker memory with parallel 50 MiB parses.
- The browser-visible behavior of the web client against this API (web repo's gates cover its side).
- The 6 integration tests that need the separate notification-socket service pair.

## Blocked on owner

1. **Public comments and user IDs.** Whether signed-out readers of a public project may see reviewer `comment` text and `user_id` values in compare and decision responses. Options: keep, hide for signed-out callers, or hide `user_id` only.
2. **Superseded marks.** Whether a mark stays historical when its content reappears (the stream's contract says yes), or becomes decidable again.
3. **Graph alias.** Whether any deployed web build calls `/ontology/graph/{iri}`; if so, approve an alias.
4. **Release timing.** Approval of the migration window and the API-before-web order above.
