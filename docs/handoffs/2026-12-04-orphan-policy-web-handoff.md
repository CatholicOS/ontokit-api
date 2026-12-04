# Orphan policy: web handoff

Rejecting a class a draft adds can leave its child classes without a parent. The API now asks what happens to them. The full contract lives in `docs/api/compare-review-tree-contract.md`; this page gives a web builder the shapes and a seed to build against.

## Flow

1. Call `POST /compare/decisions/preview` before a reject or accept. Read `orphans`. If it is empty, write as before.
2. If it holds entries, show them: label, `descendant_count`, `added_in_draft`, and `suggested_parents`. Ask the reviewer to pick a policy.
3. Send the same write again with `orphan_policy` (and `orphan_parent` for `reparent`).
4. A write sent without a policy returns 409 and changes nothing, so a stale preview cannot slip past.

## Preview

`POST /api/v1/projects/{project_id}/compare/decisions/preview`

```json
{"base":"main","head":"draft","base_sha":"<sha>","head_sha":"<sha>",
 "decision":"rejected","change_ids":["<declaration change id of Reptile>"]}
```

200 adds `orphans` to the existing preview body:

```json
{"orphans":[{
  "iri":"http://example.test/Gecko","label":"Gecko",
  "change_ids":["<id>","<id>","<id>"],
  "added_in_draft":true,"descendant_count":0,
  "surviving_parents":[],
  "suggested_parents":[{"iri":"http://example.test/Animal","label":"Animal kingdom","reason":"parent of the rejected class"}]}],
 "cascade":{"changes":3,"will_overwrite":{"accepted":0,"rejected":0}}}
```

`cascade` (new, nullable) previews `reject_descendants`: `changes` counts the extra changes it writes, and `will_overwrite.accepted` counts accepted marks it would overturn. When `accepted` is above zero, warn the reviewer and send `overwrite: true` with the write. `cascade` is null when the policy cannot apply (an orphan is an existing class, or the write is an acceptance). The 409 `orphans_need_decision` body carries the same `cascade` key.

`surviving_parents` is always empty for a reported orphan. `reason` is `"parent of the rejected class"` or `"parent in the base ontology"`. `suggested_parents` can be empty; then the reviewer must supply `orphan_parent`.

## Writes

`PUT /compare/decisions` and `POST /compare/decisions/bulk` take two new optional fields next to their existing body:

| Field | Values |
|---|---|
| `orphan_policy` | `reject_descendants`, `reparent`, `leave_undecided` |
| `orphan_parent` | class IRI; allowed only with `reparent`; omitted means each orphan's first suggestion |
| `overwrite` | PUT only (bulk already has it); `true` confirms a `reject_descendants` cascade that overturns accepted marks |

Without a policy, when orphans exist (also when accepting a child whose only parent is rejected):

```json
409 {"detail":{"code":"orphans_need_decision","orphans":[ ...same shape as preview... ]}}
```

Bulk asks once for the whole batch. Acceptance orphans accept only `reparent`; any other policy returns the same 409.

Success: `200 {"updated":10,"closure_applied":9}`. `reparent` also returns `"head_sha"`, the new head of the draft branch. Use it as `head_sha` for every later preview, write, and apply. After `reject_descendants` and `leave_undecided` the head does not change.

| Policy | Result |
|---|---|
| `reject_descendants` | Rejects the orphans and their draft-added descendants. If an orphan is an existing (not draft-added) class, returns the 409 again. |
| `reparent` | Commits the new `rdfs:subClassOf` link to the draft branch (a separate, non-default branch) and accepts it. |
| `leave_undecided` | Keeps the children, resets their accepted changes to pending, and flags them `needs_parent: true`. |

## Error codes

| Status | `detail` |
|---|---|
| 403 | `"Must be an editor or higher to review"` |
| 409 | `{code:"orphans_need_decision", orphans}` |
| 409 | `{code:"closure_rejected", reverses_rejections}` (resend with `reverse_rejections: true`) |
| 409 | `{code:"count_mismatch", will_overwrite}` (bulk with `overwrite`) |
| 409 | `{code:"count_mismatch", will_overwrite, cascade:{changes, will_overwrite:{accepted, rejected}}}` when `reject_descendants` would overturn accepted marks without `overwrite: true`; resend with it |
| 409 | `{message, base_sha, head_sha}` when refs moved; reload and retry |
| 409 | `"The compared refs moved."` when a reparent commit lost a race |
| 413 | compare too large (string) |
| 422 | `{code:"invalid_orphan_parent", message}`: target is not a surviving class, would create a cycle, would be left out of the review, or the head is not a separate branch |
| 422 | validation array when `orphan_parent` is sent without `orphan_policy: "reparent"` |
| 503 | `"The draft could not be reparented; try again"` (nothing stored; the draft head is restored) |

## needs_parent

Under `leave_undecided`, items on the flagged class carry `needs_parent: true` on `GET /compare`, `/compare/tree` and `/compare/next`. Tree counts gain `needs_parent` and `self_needs_parent`. `POST /compare/apply` reports `left_out.needs_parent` and never writes a parentless class to the pull-request branch; when nothing else is eligible it returns 422 `{message, left_out}`. The flag clears once the class gets a viable parent or its declaration is rejected.

## Seed a draft with orphans

`scripts/seed_compare_review_smoke.py` now includes an orphan case in the draft:

- `ex:Reptile` is a draft-added class under `ex:Animal`.
- `ex:Gecko` and `ex:Iguana` are draft-added children whose only parent is `ex:Reptile`.
- `ex:Basilisk` is a draft-added child of `ex:Reptile` and `ex:Fungus`. It has a surviving parent, so it never appears in `orphans`.

Run it with `DATABASE_URL`, `GIT_REPOS_BASE_PATH` and migrations in place, start `scripts/compare_review_smoke_server.py` with `ONTOKIT_SMOKE_AUTH_BYPASS=1`, then `GET /compare?base=main&head=draft`. Reject `Reptile`'s `entity_added` change. Preview and an unqualified write return Gecko and Iguana as orphans. Use a fresh seed per policy, because `reparent` moves the draft head.
