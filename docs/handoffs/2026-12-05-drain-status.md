# Work session status, 3-5 December 2026

Compare-review stream, orphan policy, and reader privacy now sit on `dev`. Nothing deployed. Eight defects and gaps stay open, and four proofs are missing.

## What landed

The work session ran from 3 to 5 December 2026. `dev` and `drain/1120-diff-generative` (the stream branch) hold identical trees as of 5 December 2026, after #99 and its sync #100.

| PR | Into | Merge commit | What it did |
| --- | --- | --- | --- |
| #91 | stream | `398134ed` | Compare fixes: result size, branch owners, blank-node refusals |
| #94 | stream | `da8a64c6` | Orphan policy: rejecting a parent that has children needs a decision |
| #96 | stream | `03c456cf` | Guard against cascade overwrites; race tests on PostgreSQL |
| #97 | stream | `98aea7e2` | Hide reviewer comments and user IDs from signed-out readers |
| #95 | `dev` | `58ba110b` | Release of the stream into `dev` (carries #91, #94, #96, #97). Includes the P1 fix for blank-node sharing in `ontokit/services/compare_service.py` (commit `520623fb`) |
| #98 | stream | `c30178a3` | Sync of `dev` into the stream after #95 |
| #99 | `dev` | `b3cd9c7f` | Hide author names and emails from signed-out readers on older public-project pages |
| #100 | stream | `2c5456af` | Sync of `dev` into the stream after #99 |

## Deployment state

- **Nothing deployed.** A merge to `dev` deploys only when `deploy/release-manifest.json` changes. That file has not changed since 7 September 2026.
- **`main` and production are untouched.** Production release is the owner's separate step.

## Owner decisions

| Date | Decision |
| --- | --- |
| 4 December 2026 | Signed-out readers do not see reviewer comments or user IDs. They still see changes and accept/reject state. |
| 4 December 2026 | Superseded decisions stay historical. |
| 4 December 2026 | No API alias for the old graph route. |
| 4 December 2026 | Rollout order: back up, migrate at low traffic, deploy API, then deploy web. Rollback means redeploying previous images, never a schema downgrade. |
| 5 December 2026 | Author names and emails are also hidden from signed-out readers on older public-project pages. |
| 5 December 2026 | User search is for project administrators only: the caller must own or administer the named project, or be a superadmin (API #103, web #106). |
| 5 December 2026 | On public projects, pull request review and comment text stays visible to readers outside the project, with names withheld. This is intended: it gives people and agents the context of a change. |

## Behavior to know

**Reader privacy.** Signed-out callers, the auth-disabled anonymous identity, and signed-in non-members get redacted identity. Project members and superadmins see everything. Route-by-route detail: `docs/api/reader-privacy.md`.

**Orphan policy.** Rejecting a parent that has children returns 409 `orphans_need_decision`, listing the orphans and the cascade. The caller then chooses:

- `reject_descendants`
- `reparent` (with `orphan_parent`)
- `leave_undecided`

Overturning earlier accepts needs `overwrite: true`. Contract: `docs/api/compare-review-tree-contract.md`.

## Evidence

Head of #99 is `62a3fc7b`.

| Gate | Result |
| --- | --- |
| `scripts/ci-local.sh` | Clean |
| Unit tests | 4691 passed, 1 skipped |
| Integration (PostgreSQL 17 with pgvector, Redis 7) | 209 passed, 6 skipped, 1 failed |
| The failure | `test_populated_compare_page_budget`: 152 ms against a 150 ms budget under full-suite load. Passed 2 of 2 run alone. |
| Websocket tests | 6 pass with their services running |
| gitleaks | Clean |
| Required checks | All six green |

## Not proven

- **Real sign-in.** No run used a real Zitadel token. Audiences were simulated through dependency overrides, except the auth-disabled path.
- **AI revise loop.** The live "Ask AI to revise" loop has not run.
- **Running environment.** No environment ran this code.

## Open defects and gaps

| Item | Severity | Detail |
| --- | --- | --- |
| Removal closure | High | Accepting a removed entity leaves that entity's other statements undecided. Needs a closure change. |
| Bulk overwrite | Medium | The bulk decision route answers 422 to a bare `overwrite`, so a client cannot confirm a cascade overturn in bulk. The contract text says bulk accepts `overwrite` for this; align code or contract. |
| User search | Resolved | On December 5, 2026, the owner chose to restrict user search to project administrators. `GET /api/v1/users/search` now requires `project_id` and answers only that project's owner or admins, or a superadmin (API #103; the web sends `project_id` from web #106). Per-route rate limiting stays open: the slowapi limiter counts in process memory and keys on the proxy address. |
| Suggestion branch names | Medium | Names embed the first 8 characters of the user ID (`suggest/<id8>/<session>`), visible to every reader. Fixing it changes the branch-naming contract. |
| Cache headers | Medium | Identity-varying responses send no `Cache-Control: private` or `Vary: Authorization`. |
| Remote sync | Low | `GET /remote-sync` shows `repo_owner` to any viewer. |
| Trailer redaction | Low | A trailer line such as `Contact: a@b.org` drops whole instead of masking the address. |
| Reply recursion | Low | Comment reply recursion has no depth bound. A thread near 1,000 levels would return 500. |
| Page-budget test | Low | `test_populated_compare_page_budget` flakes under load. |

## Next steps

**Near term**

1. Fix removal closure.
2. Let the bulk route confirm a cascade overturn.
3. ~~Restrict user search once the owner answers~~ (done December 5, 2026). Give the API a shared, per-caller rate limiter (Redis storage, user key) before wiring user search to it.
4. Add `Cache-Control: private` and `Vary: Authorization` to identity-varying responses.

**Next work session, 10-11 December 2026**

1. Run a real sign-in test against Zitadel.
2. Run the live AI revise test.
3. Release to production in the agreed order: back up, migrate at low traffic, deploy API, deploy web. Run the migration span once on a production copy first (`docs/reviews/2026-12-04-stream-to-dev-readiness.md`).
4. Change the suggestion branch-name contract.

## Related documents

- `docs/api/compare-review-tree-contract.md`
- `docs/api/reader-privacy.md`
- `docs/reviews/2026-12-04-stream-to-dev-readiness.md`
- `docs/handoffs/2026-12-04-orphan-policy-web-handoff.md`
