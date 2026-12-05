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

## Final review before merge (2026-12-04, evening)

**Verdict: ready to merge to `dev`.** The owner answered every question below, one review defect was fixed, and all gates pass on the code head. Production stays a separate step.

### What changed since the report above

The release branch merged the stream again (merge commit, no force-push). Three pull requests landed in the stream after this report: #96 (cascade overwrite guard and race tests), #97 (reviewer privacy), and #91 (apply size limit, branch owners, blank-node refusals). #94 (orphan policy) sat in the stream already. `dev` gained no commit. No migration arrived: `alembic/` matches the reviewed tree and the single head stays `c4e6a8b0d2f4`, so the lock analysis above stands unchanged.

### Owner decisions (recorded 2026-12-04)

1. **Reviewer privacy.** Hide reviewer comments and user IDs from signed-out readers. #97 implements it.
2. **Superseded decisions** stay historical.
3. **Graph route.** No alias.
4. **Rollout order.** Back up, migrate at low traffic, deploy the API, then deploy the web client. Roll back by redeploying the previous images, never by a schema downgrade.
5. **Merge.** Both stream branches may merge to `dev` once open pull requests land and checks pass. Production stays a separate step.

### Findings

**Fixed (P1): blank-node sharing could change unseen, and apply could write the wrong graph.** #91 let compare proceed when repeated indistinguishable blank nodes or unrooted cyclic components stayed the same on both sides. It compared counts and renderings, which cannot tell which copy a second reference points at. Three results followed, each reproduced with small graphs and a random fuzz checked against `rdflib.compare.isomorphic`:
- Two axiom roots sharing one leaf, against the same roots with separate leaves, compared as "no changes".
- A new reference to one of two equal sibling nodes, where a third statement also referred to one sibling, applied without error in some runs and attached the reference to the wrong node.
- An unrooted cycle that shared a node with a rooted structure lost that sharing on apply.

The earlier code refused all of these graphs. The fix restores the refusal for the risky subset only: compare raises when either graph holds repeated or cyclic blank nodes **and** any blank node with more than one reference, and equal siblings pair in order only when neither graph shares a blank node. Ordinary OWL (two classes carrying identical restrictions, repeated list members, unchanged repeated structures) still compares and applies. Five unit tests pin the cases. After the fix, two 45-second fuzz runs (about 130,000 graph pairs) found no unseen change and no wrong apply, with about 31,000 correct applies.

**Reviewed, no defect found.**
- **Orphan policy and cascade (#94, #96).** `reject_descendants` re-plans the whole selection, refuses when the re-plan still leaves an orphan, and now needs `overwrite` before it overturns an accepted mark. The plan and the write run under the branch lock after a current-ref check. The race tests pass on PostgreSQL.
- **Privacy (#97).** `GET /compare`, `/compare/next`, and `/compare/decisions` strip `comment` and `user_id` from every decision mark; `GET /analytics/changes` nulls event `user_id` and `user_name`, empties both author lists, and answers 403 to an `author` filter from a non-member. `/compare/tree`, `/compare/locate`, and `/analytics/changed-entities` carry no identity. Audience: signed-out callers and signed-in callers without a membership read the redacted form; members and superadmins read everything. Redaction runs on a per-caller copy after the cache lookup; the caches hold rows, never response bodies, and no route sets a cache header. No compare filter keys on reviewer or comment. Apply puts no reviewer comment or reviewer name into a commit message, pull request title, or description; comments feed only a snapshot hash.
- **Apply size limit (#91).** An applied result above 50 MiB answers 413 before any branch or commit.
- **Branch owners (#91).** Draft intake and apply add the owner row in the same transaction as the branch; a failed run deletes the branch and rolls the row back. A merge that deletes the source branch, and the branch delete route, remove the row. A closed pull request keeps its branch and its row.

**Open (P3).**
- A redacted mark keeps `updated_at` and any `edited_value` (the reviewer's replacement text). Both describe the change, but a reviewer wrote the text.
- Redacted `analytics/changes` events keep `commit_hash`; the older revisions route maps a hash to an author (see below).
- An unchanged unrooted component with two independent symmetries is refused (pinning handles one). Matching cost has no cap on component count: twenty 500-node rings took about 13 s.
- A cycle-free graph with repeated blank nodes and an unrelated shared blank node is now refused; the earlier code refused it too.

### Older routes that still show identity to signed-out readers (not changed; owner to decide)

These routes exist on `dev` today and sit outside the privacy decision as recorded. On a public project they answer signed-out callers with:

| Route (under `/api/v1/projects/{project_id}`) | Identity returned |
| --- | --- |
| `GET /analytics/entity/{iri}/history` | event `user_id`, `user_name`, `commit_hash` |
| `GET /analytics/activity` | `top_editors[]`: `user_id`, `user_name` |
| `GET /analytics/contributors` | `user_id`, `user_name` per contributor |
| `GET /analytics/hot-entities` | `editor_count` only (a number) |
| `GET /revisions` | commit `author_name`, `author_email`, message |
| `GET /branches` | `created_by_id`, `created_by_name`, last commit message |
| `GET /pull-requests`, `/pull-requests/{n}` | `author_id`, `author` (ID, name, email), `merged_by`, title, description |
| `GET /pull-requests/{n}/reviews` | `reviewer_id`, review body |
| `GET /pull-requests/{n}/comments` | `author_id`, `author` (ID, name, email), comment body, replies |
| `GET /pull-requests/{n}/commits` | commit `author_name`, `author_email`, message |
| `GET /projects`, `GET /projects/{id}` | `owner_id` |
| `GET /normalization/history`, `/normalization/runs/{run_id}` | `triggered_by` (user ID) |
| `GET /members` (signed-in callers only, members or not) | member `user_id`, name, email |

The stream feeds three of them more data:
- Apply and draft intake record the acting editor as branch owner, which `GET /branches` returns.
- Apply opens a pull request authored by the acting editor, so the pull request routes return that editor's ID, name, and account email.
- The change-history reconciler credits merged and imported changes to members, so entity history, activity, and contributors list more names.

Commit author email defaults to a no-reply alias unless the user opted in to a verified address. The lint, quality, and index websockets send status events without identity.

### Gates

All ran locally on code head `520623fb` (the merge plus the fix). The only later commit adds this section.

| Gate | Command | Result |
| --- | --- | --- |
| Lint, format, mypy, pyright | `box-run --max 8G -- bash scripts/ci-local.sh` | exit 0: ruff passed, 218 files formatted, mypy clean on 217 files, pyright 0 errors |
| Unit suite | `env -u GIT_REPOS_BASE_PATH -u DATABASE_URL -u REDIS_URL box-run --max 8G -- uv run --locked python -m pytest tests/unit -q` | 4,595 passed, 1 skipped, exit 0 |
| Integration suite | `box-run --max 8G -- uv run --locked python -m pytest tests/integration -q -rs` against disposable PostgreSQL 17 (pgvector) and Redis 7 containers on loopback ports | 205 passed, 6 skipped (notification sockets need a second service pair), exit 0. An earlier run on the merge commit, sharing the machine with the lint and unit jobs, had 1 failure; its name went unrecorded, and the suite passed when run alone. |
| Migrations | `alembic heads`; `upgrade i7j8k9l0m1n2`, `upgrade head`, `downgrade i7j8k9l0m1n2`, `upgrade head` | single head `c4e6a8b0d2f4`; every step exit 0; no new revision since the report |
| Production image | `docker build -f Dockerfile.prod`; container on the disposable services with `APP_ENV=production` | built; `GET /health` 200 `{"status":"healthy"}`; non-root user; no `scripts/` or `tests/` directory, neither smoke script on the filesystem, `import scripts.compare_review_smoke_server` fails |
| Secrets | `gitleaks git --log-opts=origin/dev..HEAD` | 120 commits scanned, no leaks |
| Machine-local paths | search of `git diff origin/dev..HEAD` for `/home/` | none (one match: this report's own gate row) |

Containers and the image built for these runs were removed.

### Rollout and rollback (owner-approved)

1. Back up the production database and note the current migration head.
2. Migrate at low traffic: one instance runs `alembic upgrade head`; replicas set `RUN_MIGRATIONS=0`. Rerun a step that aborts on `lock_timeout`, then confirm no invalid index remains.
3. Deploy the API.
4. Deploy the web client.
5. Watch for `compare_apply_failed`, `compare_apply_recovered`, and deadlock reports for several days.

**Rollback.** Redeploy the previous web build, the previous API image, or both. Leave the schema in place: the old image ignores the new tables and columns, and a downgrade destroys the review decisions, AI proposal ledger, and change-origin data.

### Still unproven

- The items under "Not proven" above.
- Exhaustive correctness of blank-node matching: the fuzz covers small graphs (up to five blank nodes, eight statements).
- The six notification-socket integration tests, which need a second service pair.
