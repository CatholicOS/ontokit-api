---
title: Version compare and review (API) - Plan
type: feat
date: 2026-12-04
execution: code
---

# Version compare and review (API) - Plan

Source: `docs/handoffs/2026-12-04-compare-review-api-cloud.md`. The owner decisions there are settled. The compare contract lives in `docs/api/compare.md`.

## API units

- **U1. Entity-level compare endpoint.** Built on `claude/compare-review-1204`. `GET /projects/{id}/compare` lives in `ontokit/services/compare_service.py` and `ontokit/api/routes/compare.py`. It replaces `semantic_diff()` for this purpose: that function turns every value into a plain string, which drops language tags and datatypes, and it canonicalizes the whole graph, which costs too much on large ontologies.
- **U2. Origin for every change kind.** Built on `claude/compare-review-1204-u2` as `ai_proposed_statements` (migration `c0m1p2a3r4e5`) and `StatementOriginService`. As built, translations resolve from the existing `translation_records` table instead of new rows, and the slot rule for `ai_edited` applies only to proposals on the head branch. The original design follows. The ledger records only created classes, so it cannot tag a Spanish label added to an existing class. Proposed design:
  - **Ledger.** Add a table `ai_proposed_statements(project_id, batch_id, branch, subject, predicate, object_kind, object_value, language, datatype, model, created_at)`. Index it on `(project_id, subject)` and on `(project_id, batch_id)`. Its key is the same canonical statement `compare_service.canonical_statements` produces, so a match is an exact tuple lookup.
  - **Writers.** The translation jobs, the generation routes, the suggestion sessions that come from AI, and Unit 3's draft intake each write rows in the transaction that records the proposal.
  - **Resolution.** In `apply_origins`, an item whose statement matches a row reads `ai`. A `*_changed` item whose `after` value differs from every row on its slot, but whose slot has a row in the same batch, reads `ai_edited`. Everything else reads `human`.
  - **Retention.** Purge the table under the same retention job as `llm_generated_entities`.
- **U3. Draft intake.** Built on `claude/compare-review-1204-u3` as `POST /projects/{id}/drafts` (`ontokit/api/routes/drafts.py`). As built, the rate gate is the per-role daily AI limit (one call per intake), because the app-wide slowapi limiter is configured but enforces nothing. The original design follows. Add `POST /projects/{id}/drafts`, a multipart upload with an optional `name`.
  - **Gates.** Editor role or above, the existing upload size limit, and the existing generation rate limiter's bucket.
  - **Steps.** Parse the file with the import parser, normalize it through `serialize_deterministic`, and create `draft/<slug>-<short batch id>` from the default branch head. Then commit under the branch write lock and write U2 ledger rows for every statement in `compare(default head, draft head)` with a new `batch_id`. Return `{branch, head_sha, batch_id, compare_url}`.
- **U4. Per-change decisions.** Built on `claude/compare-review-1204-u4` (migration `d1e2c3i4s5n6`). As built, `pending` resets a mark; a write against moved refs is refused with 409 instead of stored; and marks on the old head carry over flagged `stale`, or `orphaned` when the change is gone. The original design follows. Add a table `compare_decisions(id, project_id, base_ref, head_ref, base_sha, head_sha, change_id, decision ∈ {accepted, rejected, pending}, edited_value jsonb, comment, user_id, updated_at)`, unique on `(project_id, base_ref, head_ref, change_id)`.
  - **Routes.** `PUT /compare/decisions` sets marks for a list of IDs. `POST /compare/decisions/bulk` takes the compare filters and a decision, and the server expands it to IDs. `GET` merges marks into compare items as `decision`.
  - **Stale heads.** A mark stores the SHAs it was made against. When the head moves, marks whose `change_id` is still present carry over; the rest come back as `orphaned`.
  - **Migration.** The migration ships with a tested downgrade.
- **U5. Apply accepted changes.** Built on `claude/compare-review-1204-u5` as `POST /projects/{id}/compare/apply` and `compare_service.apply_accepted`. As built, additions copy statements from the head graph, so canonical blank-node text is never re-parsed, and an accepted change whose new entity is not accepted is refused instead of silently added. The original design follows. Load the base graph and apply accepted items in dependency order: an `entity_added` item before its dependents. An `entity_removed` item removes every statement on the entity. A blank value is re-parsed from its canonical rendering, and edited values replace `after`. Then serialize deterministically, commit to `review/<head>-<n>` from the base head, and open a pull request through `PullRequestService.create`, so the existing merge path, locks, and change history apply.

## Order and dependencies

U2 depends on U1's canonical statement keys. U3 needs U2's ledger, and U4 needs U1's stable IDs. U5 needs U4. The web side can build the review screen on U1 now. It filters `origin` today, but only created entities carry AI origin until U2 lands.

## Verification

U1: `pytest --no-cov -q tests/unit` and the gates in `CLAUDE.md`. U2 through U4 add migrations, so they also need an upgrade, downgrade, and upgrade on PostgreSQL 17, which this cloud session cannot run.
