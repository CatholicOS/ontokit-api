# Reader privacy

Owner decisions:

- **2026-12-04:** hide reviewer comments and user IDs from signed-out readers. They still see the changes and whether each was accepted or rejected.
- **2026-12-05:** "Hide author names and emails from signed-out readers on the older public-project pages (pull requests, revision history, branches, activity, contributors)", emails first.
- **2026-12-05:** on public projects, pull request review and comment text stays visible to readers outside the project, with the names withheld. This is intended: the text gives people and agents the context of a change. See "Work product stays verbatim" below.

## Audience

A caller sees people's identity only when signed in with a project role (viewer, suggester, editor, admin, or owner) or as a superadmin. Everyone else reads the redacted form: signed-out callers, the anonymous identity that `AUTH_MODE=disabled` hands out, and signed-in callers with no membership in the project. Private projects already refuse those callers with 403, so the redacted form appears only on public projects.

## Rules

- **Emails, names, and user IDs** read `null`. Field names stay present.
- **Lists of people** (`top_editors`, contributors, change-feed `authors`, members) read `[]`. Counts that identify nobody (`total_events`, `daily_counts`, member `total`, `editor_count`, review and comment counts) stay.
- **Commit messages** lose every trailer line that names a person (`Co-authored-by:`, `Signed-off-by:`, `Reviewed-by:`, `Acked-by:`, `Tested-by:`, `Cc:` and the like, with or without an email address) or carries an email address, and any other email address in the message (dotted domain, or any `<user@host>` in angle brackets) reads `[email hidden]`.
- **Work product stays verbatim:** pull request titles and descriptions, review and comment bodies, commit subjects and bodies (minus the trailers above), branch names, statuses, timestamps, and commit hashes.
- **Filters that confirm identity** answer 403 to a redacted reader: `GET /analytics/changes?author=` and `GET /pull-requests?author_id=`.
- **Caches** hold full rows. Redaction runs in `ontokit/services/reader_privacy.py` on the response built for one caller, after any cache read, and returns a copy; it never mutates its input.

## Routes

Paths sit under `/api/v1/projects`. "Redacted" lists what a redacted reader receives; members and superadmins receive every field unchanged.

| Route | Redacted |
| --- | --- |
| `GET ` (project list) | per project without membership: `owner_id`, `owner` → null |
| `GET /{id}` | `owner_id`, `owner` → null |
| `GET /{id}/members` | `items` → `[]`, `total` kept (signed-in callers only; signed-out callers get 401 as before) |
| `GET /{id}/pull-requests` | each item: `author_id`, `author`, `merged_by`, `merged_by_user` → null; `?author_id=` → 403 |
| `GET /{id}/pull-requests/{n}` | `author_id`, `author`, `merged_by`, `merged_by_user` → null |
| `GET /{id}/pull-requests/{n}/reviews` | `reviewer_id`, `reviewer` → null; `body` kept |
| `GET /{id}/pull-requests/{n}/comments` | `author_id`, `author` → null at every reply depth; `body` kept |
| `GET /{id}/pull-requests/{n}/commits` | `author_name`, `author_email` → null; `message` loses email trailers |
| `GET /{id}/revisions` | `author_name`, `author_email` → null; `message` loses email trailers |
| `GET /{id}/branches` | `created_by_id`, `created_by_name` → null; `commit_message` loses email trailers |
| `GET /{id}/analytics/changes` | `items[].events[].user_id`, `user_name` → null; `items[].authors`, `summary.authors` → `[]`; `?author=` → 403 (2026-12-04) |
| `GET /{id}/analytics/entity/{iri}/history` | `events[].user_id`, `user_name` → null |
| `GET /{id}/analytics/activity` | `top_editors` → `[]`; `daily_counts`, `total_events` kept |
| `GET /{id}/analytics/contributors` | `[]` |
| `GET /{id}/normalization/history` | `items[].triggered_by` → null |
| `GET /{id}/normalization/runs/{run_id}` | `triggered_by` → null |
| `GET /{id}/compare`, `/compare/next`, `/compare/decisions` | decision `comment`, `user_id` → null (2026-12-04; see [compare contract](compare-review-tree-contract.md#reader-privacy)) |

### Routes checked that carry no identity

`/analytics/changed-entities`, `/analytics/hot-entities` (`editor_count` is a number), `/compare/tree`, `/compare/locate`, `/pull-requests/{n}/diff` (file paths, counts, patch text), `/revisions/diff`, `/revisions/file`, `/normalization/status`, `/normalization/jobs`, `/normalization/jobs/{job_id}` (job result holds project ID, run ID, hash, status), lint, quality, translation coverage, ontology tree, search, and SPARQL routes. The lint, quality, index, normalization, and remote-sync websocket events carry project IDs, run or job IDs, counts, and error strings, never a user. The collaboration presence tracker (`ontokit/collab/`) holds user IDs but no route serves it. No OpenAPI schema carries example identity data.

### Decision: `commit_hash` stays

Redacted change-feed and entity-history events keep `commit_hash`. Readers need it to open the matching revision diff, and every route that maps a hash to its author (`/revisions`, `/pull-requests/{n}/commits`) is redacted for the same readers. The git data itself still names authors; see below.

## What this cannot redact

These surfaces expose identity through content or git history. Redacting them would mean rewriting git history or ontology content, which this change does not attempt.

- **Ontology content.** `/revisions/file`, `/revisions/diff` and `/pull-requests/{n}/diff` patches, `/compare` values, and change-event `old_values`/`new_values` return the ontology as written. A `dc:creator`, `dcterms:contributor`, or `skos:note` that names a person or holds an email reaches every reader of a public project.
- **Git history outside the API.** The API serves no git smart-HTTP, bundle, or archive route. A project mirrored to GitHub through the integration publishes its commits, with author names and emails, on GitHub. Commit author email defaults to a no-reply alias unless the user opted in to a verified address.
- **Free text people wrote.** Pull request titles and descriptions, review and comment bodies, and commit subjects stay verbatim as work product. If an author typed a name or an email into them, a redacted reader sees it.
- **Edited values on compare marks** (2026-12-04 P3): `edited_value` holds a reviewer's replacement text.
- **Suggestion branch names.** A signed-in suggester's branch is named `suggest/<first 8 characters of the user ID>/<session>`, so branch lists, pull request `source_branch`, and revision `refs` show that prefix to every reader. It links a suggester's branches to each other and narrows who the suggester is. Dropping the prefix changes the branch-naming contract and needs its own change.

## Related surfaces outside this decision

- `GET /api/v1/users/search?project_id=<uuid>&q=<text>` returns accounts' `display_name` and `email` for the add-member autocomplete. On December 5, 2026, the owner restricted it to project administrators: the caller must own or administer `project_id` (the same rule as adding a member), or be a superadmin. Editors, suggesters, viewers, and non-members get 403 before the directory lookup runs; an unknown or hidden project gives 404, and a demo project 403. A missing `project_id` gives 422. Signed-out callers get 401, and the shared browse-only identity under `AUTH_MODE=disabled` gets 403. Queries run 2 to 100 characters, and `limit` tops out at 20 (default 10). The route has no per-route rate limit: the app's slowapi `Limiter` keeps counts in process memory and keys on the remote address, which behind the proxy is the proxy, so a real per-caller limit needs shared Redis storage and a user key, a separate change.
- PR Party (`/pr-party/*`) shows GitHub logins from a separate, signed-in registry feature.

## Web-facing type changes

These response fields change from `string` to `string | null` (they were always present and required; now they may hold `null`). The web client must treat each as nullable:

| Schema | Field |
| --- | --- |
| `ProjectResponse` | `owner_id` |
| `PRResponse` | `author_id` |
| `ReviewResponse` | `reviewer_id` |
| `CommentResponse` | `author_id` |
| `PRCommit` | `author_name`, `author_email` |
| `RevisionCommit` | `author_name`, `author_email` |

These fields were already nullable but now read `null` for redacted readers, so screens that assumed a value must cope: `ProjectResponse.owner`, `PRResponse.author`, `merged_by`, `merged_by_user`, `ReviewResponse.reviewer`, `CommentResponse.author`, `BranchInfo.created_by_id`, `created_by_name`, `ChangeEvent.user_id`, `user_name`, `NormalizationRunResponse.triggered_by`. These arrays may now be empty while counts are not zero: `ProjectActivity.top_editors`, the contributors list, and `MemberListResponse.items`.
