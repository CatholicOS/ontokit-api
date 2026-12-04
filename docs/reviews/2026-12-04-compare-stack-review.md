# Compare-and-review API adversarial review

Reviewed `origin/drain/1120-diff-generative..f168bbee` on `review/compare-stack-1204`. The locations in the findings identify code in the audited tip. The endpoint contract describes the reviewed branch after fixes.

**Release verdict** · Hold production rollout until the PostgreSQL-backed scale and migration gates run. Some anonymous RDF structures now return an explicit error. Production support for those structures requires a component-level review representation.

## P1 findings

| Finding and original location | Concrete failure | Fix |
| --- | --- | --- |
| Entity-removal cascade — `ontokit/services/compare_service.py:791` | Accept removing a class declaration and reject removing its label. The generated branch deletes the label anyway. A label that is unchanged between refs can also disappear. | Apply the declaration represented by the item. The tests independently verify a selective removal and the graph after accepting all removals. `55af0b1c` |
| Blank-node materialization mutates other statements — `ontokit/services/compare_service.py:727`, `:739` | Removing one restriction can delete a descendant used by a retained restriction. Adding two references to one new blank node creates two separate nodes. An accepted named triple with `rdf:nil` as predicate and object is mistaken for a virtual axiom carrier. | Protect descendants reachable from retained edges. Use an explicit virtual-axiom marker and share a mapping for added nodes. Reuse a retained matching root for a newly accepted second reference. RDFLib isomorphism verifies the resulting graphs independently. `ab715dc7`, `ee93965e`, `5296cbf6` |
| Apply reuses stale acceptance — `ontokit/api/routes/compare.py:380`, `:439`, `ontokit/services/compare_decision_service.py:94` | An editor accepts a Spanish translation, either ref advances, and another editor submits the newly returned SHAs. The old acceptance is silently applied to the new pair. | Mark staleness against both SHAs and return 409 when a still-present acceptance needs reconfirmation. `03cbe4f0` |
| Apply can delete a durable PR’s source branch — `ontokit/api/routes/compare.py:495`, `ontokit/services/pull_request_service.py:350` | PR allocation commits successfully, then a notification or response refresh raises. The broad handler deletes the branch and leaves an open PR pointing at a missing ref. | Separate durable allocation from finalization using the existing PR service. Compensate before allocation succeeds and keep the branch afterward. `de165288` |
| A context-capable parser crosses the project input boundary — `ontokit/api/routes/compare.py:85`, `ontokit/api/routes/drafts.py:66`, `ontokit/services/ontology.py:32` | A legitimate JSON-LD ontology may depend on an external context. The request delegates resource resolution to the RDF parser even though the API is meant to compare project-local snapshots. | Allow local RDF parser formats for this stack. The regressions use inline JSON-LD and verify it is refused without resolving any resource. `af419d51` |

## P2 findings

| Finding and original location | Concrete failure | Fix or remaining work |
| --- | --- | --- |
| Refs and decisions race with writes — `ontokit/api/routes/compare.py:252`, `:323`, `:457`, `ontokit/services/compare_decision_service.py:149` | A draft commit appears after the comparison is computed and a bulk action writes decisions against the old snapshot. A reviewer rejects an item while another request builds the apply branch, and the now-rejected item lands in the PR. Overlapping upserts can also acquire rows in different orders. | Recheck refs under ordered write locks. Select and store bulk marks in the same transaction, sort upsert IDs and confirm accepted marks again before PR allocation. The tests move refs or decisions between computation and persistence. Git clients that write directly still need a repository-side guard or reconciliation. `de165288`, `3e23e78a` |
| Failure cleanup can delete a preexisting branch — `ontokit/api/routes/compare.py:467`, `ontokit/api/routes/drafts.py:183` | The generated branch name collides with an existing ref. Creation raises and the exception path deletes the prior branch. | Compensate only after successful creation. The commit also checks the expected starting branch head. Tests force a harmless name collision in a disposable test repository. `de165288`, `cc1efd3a` |
| Cursor offsets use mutable membership — `ontokit/services/compare_service.py:598`, `:633` | The first page of an undecided filter returns A. Accepting A removes it from the matching list, so the former offset jumps over B on the next page. | Bind cursors for mutable origin and decision filters to a digest of the ordered matching IDs. Membership changes return 409. `487a245c` |
| Punning selects lifecycle IDs in hash iteration order — `ontokit/services/compare_service.py:503` | A resource is declared as both an OWL class and named individual. Different server processes can choose different declarations for `entity_added`, changing the ID and its dependency links. | Order declarations by the OWL type precedence before choosing the lifecycle item. Test both addition and removal. `649a04a9` |
| Blank topology can disappear from the diff — `ontokit/services/compare_service.py:248`, `:305` | An isolated cyclic set has no unreferenced root. Two structurally equivalent blank targets on one predicate collapse to one canonical set member. `@EN` versus `@en` inside a restriction reports a spurious change. | Refuse cyclic, over-depth, and certain indistinguishable blank structures. Normalize nested language tags. Compare also rejects changed sharing between otherwise unchanged anchors, including when unrelated named changes are present. Component-level review items remain open. `1b7ee131`, `5045f84b`, `5296cbf6`, `085e0208` |
| Turtle claimed to be deterministic retained parser IDs — `ontokit/git/bare_repository.py:1434`, `:1444` | Round trips with a shared anonymous node emit different Turtle blank labels. Reordering input triples changes generated namespace prefixes. Multiple ontology IRIs can change the selected base. | Canonicalize blank identifiers, order Turtle input triples and namespaces, and select a deterministic ontology base. Test absolute IRI fidelity and byte equality across independent parses and input orders. `4cb9d483`, `6b38ebff` |
| Draft body and compare response caps were incomplete — `ontokit/api/routes/drafts.py:124`, `:154`, `ontokit/api/routes/compare.py:104`, `:240`, `:353` | Multipart spooling starts before the upload route’s file read limit. A correctly formed RDF upload can declare an unrelated media type. A 500-row page can still emit megabytes, and the stored decision endpoint can emit all historical notes at once. | Bound the whole draft request before multipart parsing, check the file media type, cap source and normalized draft bytes, add an 8 MiB compare response cap and paginate stored decisions. Bound cached comparisons by estimated retained size. Limit anonymous rendering to 1 MiB per value and 64 MiB of accumulated text per graph canonicalizer. Full graph parsing still precedes the delta cap. `a261f4b8`, `4ed5c42b`, `d47b1cb0`, `3a1ab127`, `28c5985a`, `e40d4ac7` |
| Ref resolution performed work outside the read contract — `ontokit/git/bare_repository.py:151`, `:182`, `ontokit/api/routes/drafts.py:88` | A broken symbolic HEAD can take the generic resolver’s repair path or return a raw Git error, and a missing ref can trigger a history walk. Draft intake accepted a commit in its branch field. | Resolve project-local branches, HEAD and commit IDs read-only with pygit2. Require a named branch for draft intake. Resolution uses the project’s bare repository directly through pygit2. `e4ef7d6a` |
| AI origin leaks across branches and assumes ambiguous edits — `ontokit/services/statement_origin_service.py:80`, `:129`, `:163` | Two drafts add the same translation. One gets credited to the other batch. Adding a second parent while the AI parent remains labels the new parent as AI-edited. Draft-supplied anonymous axioms appear human. | Scope exact matching to a named head branch, infer edits only for a single proposal and a single value in that typed slot, and record anonymous axiom IDs. Commit-level ancestry remains open. A reset or branch-name reuse can misattribute legacy proposals. Direct commit queries use the graph-backed translation and existing entity ledgers for attribution. `d156ba72` |
| A provisional translation can be credited as committed AI — `ontokit/services/statement_origin_service.py:95`, `ontokit/services/translation_service.py:203` | A matching translation record exists but never changed Git. A human types the same translation and compare credits AI. | Require the compared head’s matching OWL provenance annotation and a non-rejected row with the recorded digest. `68cf397a` |
| Dependency checks cover the statement’s subject only — `ontokit/services/compare_service.py:529`, `ontokit/api/routes/compare.py:443` | A reviewer accepts an edge from an existing class to a newly declared class but rejects the latter declaration. The edge appears in the PR. The same issue affects property declarations and IRIs inside restrictions. | Expose `depends_on_ids` and require accepted declarations for changed subjects, newly declared predicates and target IRIs, and references inside anonymous closures. `7c2882ec` |
| An edit can store an invalid typed literal — `ontokit/services/compare_decision_service.py:45` | Accept an edit of `"unknown"` to an integer annotation. It stores an ill-typed accepted value and can write an invalid ontology literal. | Validate the edit with RDFLib for recognized datatypes and preserve the supplied lexical form when building the literal. `18bfdf39` |
| Process interruption and Git/DB recovery — `ontokit/api/routes/compare.py:467`, `ontokit/api/routes/drafts.py:186` | The process exits after a Git write and before the SQL transaction commits. An abandoned branch can survive without a proposal ledger or PR record. An out-of-process Git writer also bypasses application branch locks. | Open. A persistent operation record and reconciler are needed to recover partial work and verify ref expectations across systems. |
| Editor quota and repeated per-page work at the intended scale — `ontokit/api/routes/drafts.py:97`, `:166`, `ontokit/api/routes/compare.py:170`, `:216`, `ontokit/services/compare_service.py:645` | Redis failure opens the draft editor quota, and owner/admin limits are unlimited by policy. Walking 50,000 items takes 100 pages at the cap and repeats decision loads, origin tagging and summary scans on every page. | Editor uploads now return 503 during metering outages. Owner and admin quotas remain unlimited under the project policy. Shared draft/apply CPU admission and PostgreSQL profiling with populated ledgers are open. `8f1ca227` |

## P3 findings

| Finding and original location | Scenario and follow-up |
| --- | --- |
| Rename and import boundaries were implicit — `ontokit/services/compare_service.py:433`, `:446` | Different IRIs compare as removal and addition. `owl:imports` declarations compare as edges. A changed external import body is outside a two-file snapshot. Document those boundaries and keep compatibility tests for them. RDF graph sets already deduplicate repeated identical triples. |
| Review branch ownership metadata — `ontokit/api/routes/drafts.py:188`, `ontokit/api/routes/compare.py:467`, neighbor `ontokit/api/routes/projects.py:1320` | The editor who created a draft may be unable to delete it because the ordinary branch deletion route consults branch ownership metadata. Reuse the normal branch metadata lifecycle in a follow-up. |
| Tests mirrored the implementation — `tests/unit/test_compare_apply.py:42`, `tests/unit/test_compare_decisions.py:302`, `tests/unit/test_statement_origin_service.py:210`, `tests/unit/test_compare_service.py:362` | Applying and comparing with the same blank-node canonicalizer can hide graph corruption. The original migration test mocked Alembic, the origin precedence test never seeded both ledgers, and the 50,000-change test times only in-memory compare and one page. The new RDF tests use isomorphism, the origin test exercises both ledgers, and both migration directions render actual PostgreSQL DDL offline. A synthetic full HTTP traversal is recorded below. A live migration cycle remains pending. |

## Final endpoint contract

Paths below start with `/api/v1/projects/{project_id}`. The project ID is a UUID. Read access follows the project’s visibility and membership rules. Public project reads expose the compare items and stored reviewer marks, including their comments and recorded user IDs. Writes use the standard authenticated-write dependency and require owner, admin or editor access. Standard FastAPI request validation returns 422. Missing protected-write authentication returns 401. Read-only mode and insufficient project access return 403. Unexpected infrastructure errors follow the API’s normal 500 handling.

Shared response shapes:

- `Value` has `kind` (`literal`, `iri` or `blank`), `value`, nullable `language` and nullable `datatype`. Blank values use a structural rendering. Literal comparison preserves language and datatype distinctions with RDFLib’s usual lexical normalization.
- `Mark` has `decision` (`accepted`, `rejected`, `pending`), nullable `edited_value` of type `Value`, nullable `comment`, nullable `user_id`, nullable ISO `updated_at` and `stale`. A mark is stale when either commit differs. The filter value `undecided` selects items with no stored mark. A stale stored mark still appears in compare and can be inspected or overwritten.
- Decision and apply request bodies carry `base`, `head`, `base_sha` and `head_sha`. Ref names are nonempty strings up to 255 characters without NUL. Request snapshot SHAs accept 7–64 lowercase hexadecimal characters and are checked as prefixes against the resolved commits. Clients can send the complete SHAs returned by compare.
- Ref resolution uses project-local branch names, commit IDs or unambiguous 7–40 hexadecimal commit prefixes. `HEAD` resolves read-only, falling back to the default branch if its symbolic target is broken. Draft intake and apply-to-base have specific branch requirements detailed below.

### GET `/compare`

Required query parameters are `base` and `head`. Optional parameters are `limit` (default 100, range 1–500), `cursor` (opaque, up to 512 characters), and repeatable `change_type`, `language`, `origin`, `entity_type`, and `decision`. Origin values are `human`, `ai` and `ai_edited`. `decision` accepts the three stored decisions and `undecided`. Languages match case-insensitively. The list caps are 50 for change type, language and entity type, three for origin and four for decision. Language and entity-type strings may contain up to 64 characters.

- **200** · `{base, head, base_sha, head_sha, summary, total, items, next_cursor}`. `summary` includes `by_change_type`, `by_language`, `by_origin`, `by_decision`, `entities_changed` and `total_changes` across the whole comparison. `summary.pull_request` is null or `{id, number, branch, status}` for the latest compare apply PR for the named base/head pair. `status` is `open`, `closed` or `merged`. Use this field to recover the PR link after a reload. `total` counts filtered items. Each item has `change_id`, `entity: {iri, type, label}`, `change_type`, `property`, `language`, `before`, `after`, `origin`, `batch_id`, `depends_on`, `depends_on_ids`, and nullable `decision` of type `Mark`. Anonymous axioms have an empty property and a synthetic IRI. Change types are `entity_added`, `entity_removed`, the added/changed/removed forms for `label`, `definition` and `annotation`, and the added/removed forms for `parent`, `edge` and `axiom`. `next_cursor` is null on the last page. Compact JSON is limited to 8 MiB.
- **404** · Project, repository history, ref or ontology file missing.
- **409** · Cursor refs moved or mutable filter membership changed.
- **413** · RDF source exceeds 50 MiB, comparison exceeds 250,000 changed statements or the anonymous nesting or rendering limit, or the serialized page exceeds 8 MiB.
- **422** · Invalid query/cursor, unsupported format, malformed RDF, or an anonymous graph structure the review cannot represent.

### POST `/drafts`

Send multipart form data with required `file` and optional `base` (named project branch, default is the project default), `name` (up to 80 characters) and `model` (up to 255 characters). The file may be RDF/XML, Turtle, N3 or N-Triples. The file part accepts RDF media types and generic binary or plain text for clients that provide no specific RDF type. The stored project ontology must be Turtle. Intake allows 50 MiB of file data plus 64 KiB of request framing. The editor allowance is 500 per project-user per UTC day. Owner/admin roles are unlimited by the existing rate policy.

- **201** · `{branch, base, base_sha, head_sha, batch_id, changes, statements_recorded, compare_url}`. Intake commits normalized Turtle to `draft/<slug>-<suffix>`. `changes` counts compare items. `statements_recorded` counts both sides of replacements and includes anonymous axioms.
- **400** · Malformed multipart or invalid declared body length.
- **404** · Project or its ontology history is missing.
- **413** · Request, source upload, normalized output or comparison exceeds its cap.
- **415** · Unsupported file-part media type.
- **422** · Invalid fields, unsupported filename extension, unavailable base branch, unsuitable project format, empty file, invalid RDF, or no diff.
- **429** · Editor has exhausted the daily allowance.
- **503** · Required rate meter unavailable or branch/ledger persistence fails.

### PUT `/compare/decisions`

JSON body takes the shared target and `decisions` with 1–500 entries. Each entry has `change_id`, `decision`, and optional `edited_value` (up to 10,000 characters) and `comment` (up to 4,000 characters). An edit requires an acceptance and a label, definition or annotation addition or replacement with a literal after-value. The edit retains the original language/datatype and must satisfy known datatype constraints. Later duplicate IDs in the same request win.

- **200** · `{updated}`, the count of distinct stored IDs.
- **404** · Project, repository history, ref or ontology file missing.
- **409** · A reviewed ref moved before persistence.
- **413** · Comparison source, delta or anonymous-structure limit exceeded.
- **422** · Invalid body, unknown change IDs, unsupported edits, or RDF comparison failure.

### POST `/compare/decisions/bulk`

JSON body takes the shared target, required `filters`, required `decision` and optional `comment` (up to 4,000 characters). `filters` accepts the compare filter arrays with the same list count limits. Filter keys default to empty arrays, so `{}` means all current items. The route evaluates the filter and writes the matching marks in one review transaction.

- **200** · `{updated}`, including zero when nothing matches.
- **404**, **409**, **413**, **422** · Same ref/snapshot/compare/validation categories as the individual write.

### GET `/compare/decisions`

Required query parameters are `base` and `head`. Optional `limit` defaults to 100 with range 1–500. Optional `cursor` is the last returned 32-character lowercase hexadecimal change ID. Results use ascending ID order. Each request reads current marks after that keyset position for the named pair.

- **200** · `{base, head, base_sha, head_sha, items, next_cursor}`. Each item is a `Mark` with a required string `user_id` plus `change_id`, the recorded `base_sha` and `head_sha`, and `orphaned`. `orphaned` means the change ID is absent from the current diff. `next_cursor` is null on the last page.
- **404**, **413**, **422** · Missing project/ref/file, exceeded source/delta/anonymous-structure limits, or validation/RDF comparison failure, respectively.

### POST `/compare/apply`

JSON body takes the shared target and optional `title` (1–500 characters) and `description` (up to 20,000 characters). `base` must name a project branch and the project ontology must be Turtle. The route reapplies the accepted changes to the pinned base, commits to `review/<slug>-<suffix>`, and opens a normal PR into the base branch. The response represents a committed local PR even if optional post-claim finalization fails.

The apply snapshot covers the resolved commits and current change decisions, including edits and comments. Re-saving identical decisions keeps the snapshot unchanged. An unchanged snapshot returns the recorded PR even if it has since been closed or merged. A changed snapshot refreshes the current open PR and its branch. After a close or merge, a changed snapshot opens a new PR. An unchanged retry also leaves the existing title and description in place. On refresh, pass either optional field to edit that value.

- **201** · `{branch, commit_sha, applied, pull_request_number, pull_request_id, already_existed: false}` for a new PR.
- **200** · The same shape with `already_existed: true` for a snapshot retry or refresh of an existing open PR. On a refresh, the commit SHA can change while the branch, ID and number stay stable.
- **400** · Normal PR claim validation fails, for example if a required source or target branch is absent at claim.
- **404** · Project, repository history, ref or ontology file missing at initial resolution.
- **409** · Ref movement, a surviving stale acceptance, decisions changing during materialization, an independently moved review branch, a materialization conflict, or an open PR already exists for the source branch.
- **413** · Source, semantic diff or anonymous-depth limit exceeded.
- **422** · Invalid target or body, non-Turtle project, base resolves as a commit instead of a branch, no accepted items, or a missing accepted declaration. A dependency failure returns `detail: {message, missing_entity_changes}`.
- **503** · Review branch creation or commit failed before PR allocation.


### Populated-ledger performance follow-up

PostgreSQL compare reads use one consistent transaction snapshot. Committed writes to the decision, proposal, translation, or generated-entity ledgers advance a project revision. Each compare page reuses the sorted origin and decision state while that revision and the compared refs match, and reads full reviewer marks only for visible changes. The immutable diff and these prepared results share the existing 128 MiB estimated cache budget. Cursor semantics and the 8 MiB response limit still apply.

A 100-page traversal of 50,000 synthetic annotation additions, with 50,000 proposal rows and 25,000 stored decisions, used a real bare Git repository and PostgreSQL 17 on an Intel Core 7 240H. The cold figure starts with an empty compare cache. The timings are request times through ASGI at 500 changes per page.

| Measurement | Before | After |
| --- | ---: | ---: |
| Cold first page | 4.031 s | 2.681 s |
| Warm median | 1.820 s | 0.015 s |
| Slowest warm page | 2.075 s | 0.185 s |
| Full traversal | 185.046 s | 4.415 s |
| Ledger ORM rows hydrated on a warm page | 75,000 | 250 |


## Verification and remaining work

| Gate on code tip `6b38ebff` | Result |
| --- | --- |
| `uv run ruff check ontokit/ tests/` | Passed |
| `bash scripts/typecheck.sh` | Passed, 211 source files |
| `uv run pytest tests/ --ignore=tests/integration -q --no-cov -rs` | 4,448 passed, 1 skipped |
| `uv run pytest tests/integration/test_git_operations.py tests/integration/test_project_workflow.py -q --no-cov` | 15 passed |
| PostgreSQL DDL generation | Both revisions rendered on upgrade and downgrade |

- The HTTP tests ran on the host because the sandbox stalled inside the HTTP test client. The dependencies came from the locked local uv cache. The first full suite caught a 415 response masking the standard read-only 403 on draft intake. The middleware correction preserved the authorization check and the final suite passed.
- Exercised 50,000 synthetic annotation additions through the ASGI compare route and a real bare Git repository. All 100 pages at 500 items produced 50,000 unique IDs. The first page took 2.123 seconds and the full walk took 19.415 seconds. Responses totaled 19,172,056 bytes and process peak RSS was 326,364 KiB. The route invoked the stubbed database read twice per page. This run measures an empty ledger and excludes PostgreSQL latency, API network latency and concurrent reviewers.
- Generated PostgreSQL SQL for `alembic upgrade l0m1n2o3p4q5:d1e2c3i4s5n6 --sql` and `alembic downgrade d1e2c3i4s5n6:l0m1n2o3p4q5 --sql`. The SQL creates both tables in dependency order and drops decisions before the proposal ledger. Live migration and lock behavior require a disposable PostgreSQL database.
- Service-dependent integration suites remain pending. Compare-specific coverage includes `test_compare_decisions_postgres.py`, `test_statement_origin_postgres.py`, `test_draft_intake_round_trip.py`, `test_distinct_decisions.py` and `test_pull_request_concurrency.py`. The existing Redis-dependent unit case in `test_github_push_webhook_sync.py` was skipped because `REDIS_URL` was unset.
- Considered full blank-component review items, proposal commit ancestry, optimistic per-reviewer revisions, a durable Git/DB operation log, DB-backed page overlays, shared compute admission and draft branch metadata. These remain follow-up work. AI revision requests, import traversal and rename inference fall outside this stack’s API contract.
- The external peer review path required access outside the worker scope. The review used three independent local reads and reproduced actionable findings with local RDF, Git, SQLite-backed decision and HTTP tests.
