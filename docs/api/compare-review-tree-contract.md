# Compare review API contract

All paths below are relative to `/api/v1/projects/{project_id}`, where `project_id` is a UUID. GET routes use project read access, including signed-out access to public projects. Preview, PUT, bulk, apply, and revise require an authenticated project owner, admin, or editor. Each lookup is scoped to the project in the URL. For change types and RDF matching rules, see [Entity-level compare](compare.md).

## Reader privacy

Owner decision, 2026-12-04: hide comments and user IDs from signed-out readers. They still see the changes and whether each was accepted or rejected. On 2026-12-05 the owner extended the rule to author names and emails on the older routes (pull requests, revisions, branches, activity, contributors, members, project owner, normalization runs); [Reader privacy](reader-privacy.md) holds the full route table, the rules, and what cannot be redacted.

A caller sees reviewer and author identity only when signed in with a project role (viewer, editor, admin, or owner) or as a superadmin. Everyone else is a redacted reader: signed-out callers, auth-disabled anonymous identities, and signed-in callers with no membership in the project. A signed-in non-member is redacted because the project role model gives that caller no viewer standing; a public project only lets them read.

For a redacted reader, these fields stay present and read null (or an empty list where noted). Nothing else changes: decisions, states, edited values, timestamps, counts, and filters behave as before.

| Route | Redacted fields |
| --- | --- |
| `GET /compare` | `items[].decision.comment`, `items[].decision.user_id` |
| `GET /compare/next` | `change.decision.comment`, `change.decision.user_id` |
| `GET /compare/decisions` | `items[].comment`, `items[].user_id` |
| `GET /analytics/changes` | `items[].events[].user_id`, `items[].events[].user_name`, `items[].authors` (empty list), `summary.authors` (empty list) |
| `GET /analytics/entity/{iri}/history` | `events[].user_id`, `events[].user_name` |
| `GET /analytics/activity` | `top_editors` (empty list) |
| `GET /analytics/contributors` | the whole list (empty list) |

`GET /compare/tree`, `GET /compare/locate`, and `GET /analytics/changed-entities` carry no reviewer or author identity for any caller. `GET /analytics/changes?author=` returns 403 to a redacted reader, because a filtered feed would confirm who wrote what. `user_id` on `Mark` (and `user_id` on the other schemas listed above) is therefore `string | null` for every caller; clients must tolerate null. Caches hold the full rows; redaction runs on each response after the cache read, in `ontokit/services/reader_privacy.py`, and returns a copy, so one caller's body never reaches another audience. Redacted events keep `commit_hash`: the routes that map a hash to its author are redacted for the same readers.

## References, filters, and decision state

All endpoints take `base` and `head`. Each is a 1–255 character ref without a NUL. The comparison resolves a project branch, `HEAD`, or a 7–40 character hexadecimal commit reference. Write and preview bodies also require `base_sha` and `head_sha`, the reviewed commit SHAs. The body validator takes 7–64 lowercase hex characters and the server checks them as prefixes of the resolved SHAs. Send the full SHAs from the read response.

`GET /compare`, `GET /compare/tree`, and `GET /compare/next` take these query filters. Send one query parameter per value for repeatable keys. Preview and bulk take them in a JSON `filters` object, with arrays for repeatable keys. Omitted or empty arrays impose no filter, except for the decision defaults documented below. Values within a key are ORed and different keys are ANDed.

| Key | Shape | Selection |
|---|---|---|
| `change_type` | Up to 50 enum values | `entity_added`, `entity_removed`, `label_added`, `label_changed`, `label_removed`, `definition_added`, `definition_changed`, `definition_removed`, `annotation_added`, `annotation_changed`, `annotation_removed`, `parent_added`, `parent_removed`, `edge_added`, `edge_removed`, `axiom_added`, `axiom_removed` |
| `language` | Up to 50 strings | Case-insensitive language tag. An untagged item never matches a nonempty language filter. |
| `origin` | Up to 3 enum values | `human`, `ai`, `ai_edited` |
| `entity_type` | Up to 50 strings | Exact match. Known values are `class`, `object_property`, `datatype_property`, `annotation_property`, `property`, `individual`, and `axiom`. |
| `decision` | Up to 5 enum values | `accepted`, `rejected`, `pending`, `undecided`, `needs_renewal` |
| `entity` | Up to 50 IRIs | Exact entity IRI match |
| `subtree` | One IRI | The named class or property and its distinct descendants. Unknown IRIs match nothing. |

Query values for `language` and `entity_type` are at most 64 characters without NUL. JSON arrays for those two keys accept strings without that per-value constraint. An IRI filter must have a scheme followed by a colon and contain neither whitespace nor a NUL.

Surviving entities use head parents and removed entities use base parents. Subtree filters match a move's structural items when the moved entity or an old parent is in scope. Other changes on a moved entity match through the head placement. Filtered Tree and Next paths through a shared descendant go through the requested subtree.

Marks are scoped to the project, the supplied ref names, and the change ID. A mark is `current` when the change is present and its dependency fingerprint matches. The fingerprint records the sorted change IDs on each depended-on declaration. A null legacy fingerprint is empty. A missing change or changed fingerprint makes a mark `stale`. An explicit replacement link makes it `superseded`. A live replacement item carries `supersedes` when the old mark was accepted or rejected.

The `accepted`, `rejected`, and `pending` filters match current marks. `undecided` matches unmarked items and current pending marks. `needs_renewal` matches live items with stale marks and live items carrying `supersedes`. Historical marks for absent changes appear in the decision ledger. An unfiltered comparison can show a resurfaced superseded item alongside its historical mark. It remains historical if that content reappears.

## Compare item shape

The types below describe JSON fields. `?` means a field can be omitted. A union with `null` describes an explicit nullable value.

```ts
type Value = {
  kind: "literal" | "iri" | "blank"
  value: string
  language: string | null
  datatype: string | null
}
type Decision = "accepted" | "rejected" | "pending"
type State = "current" | "stale" | "superseded"
type Mark = {
  decision: Decision
  edited_value: Value | null
  comment: string | null
  user_id: string | null
  updated_at: string | null
  state: State
  superseded_by: string | null
}
type Supersedes = {
  change_id: string
  decision: "accepted" | "rejected"
  edited_value: Value | null
}
type CompareItem = {
  change_id: string
  entity: { iri: string; type: string | null; label: string }
  change_type: string
  property: string
  language: string | null
  before: Value | null
  after: Value | null
  origin: "human" | "ai" | "ai_edited"
  batch_id: string | null
  depends_on: string | null
  depends_on_ids: string[]
  decision: Mark | null
  supersedes: Supersedes | null
  needs_parent: boolean
}
```

Response change IDs are 32 lowercase hex characters. `property` is empty for anonymous axioms. A blank node's `value` is its canonical rendering. `depends_on` is the first declaration dependency for compatibility. `depends_on_ids` contains all declaration dependencies. `state` replaces the earlier boolean `stale`.

## GET /compare

Query `base`, `head`, the filters above, optional `limit` (1–500, default 100), and optional opaque `cursor` (at most 512 characters).

200 body `{base, head, base_sha, head_sha, summary, total, items: CompareItem[], next_cursor: string | null}`.

`total` is the filtered item count. `summary` always describes the full live comparison. It contains `by_change_type`, `by_language`, `by_origin`, and `by_decision` (maps from strings to counts), `entities_changed`, `total_changes`, `needs_renewal`, and `pull_request`. Decision counts group unmarked items under `undecided` and count current `pending` separately. Stale and superseded marks are omitted from `by_decision`. `needs_renewal` is the count of live items matching that filter. `pull_request` is null or `{id, number, branch, status}`, where status is `open`, `merged`, or `closed`.

The cursor binds to the project, ref names, resolved SHAs, filters, and the result membership of origin and decision filters. Restart on a 409. A malformed cursor or one from different non-scope filters returns 422. The string detail distinguishes the conditions in the error table below.

## GET /compare/tree

Query `base`, `head`, filters, `kind=class|property` (default `class`), and optional single `parent` IRI.

```ts
type TreeResponse = {
  base_sha: string
  head_sha: string
  parent: string | null
  nodes: {
    iri: string
    label: string
    entity_type: string
    status: "added" | "removed" | "changed" | "moved" | "moved_from" | "unchanged"
    moved_from: string[]
    moved_to: string[]
    has_children: boolean
    counts: {
      matching: number
      undecided: number
      accepted: number
      rejected: number
      ai: number
      self_matching: number
      self_undecided: number
      self_accepted: number
      self_rejected: number
      self_ai: number
      needs_parent: number
      self_needs_parent: number
    }
  }[]
  unplaced?: { matching: number; undecided: number }
}
```

The 200 response returns one level sorted by case-insensitive label, with IRI as the tie-breaker. Omit `parent` for roots and `parent: null` in the response. `unplaced` appears only at roots and counts matching anonymous axioms and other items with no class or property placement. Individuals can be filtered in the List response.

A row appears if its subtree has matching items or a matching move ghost. Subtree counts include each change once even when multiple paths reach it. The `self_*` counts cover that row alone. `accepted` and `rejected` count current decisions. `undecided` includes unmarked items and current pending decisions. Stale and superseded marks can contribute to `matching` without contributing to a decision count. `ai` counts matching units with origin `ai` or `ai_edited`, independently of decision state.

When any structural item in a move matches, the effective row has status `moved` at its in-scope head placements, and a terminal `moved_from` ghost appears at each in-scope old parent. The ghost has zero counts. The tree counts the whole move as one decision unit on the effective row and once per ancestor subtree, including when the ancestor reaches several head placements. A move counts as accepted or rejected when all members have that current decision, and as undecided when any member is unmarked or current pending. A move contributes one to `ai` when any matching member has AI origin. `moved_from` contains old parent IRIs on the effective row, and `moved_to` contains new parent IRIs on the ghost. Both fields default to empty arrays on other rows.

`needs_parent` counts distinct flagged classes with a matching item in the subtree. `self_needs_parent` is 1 for a flagged matching class row and 0 otherwise. Move ghosts and property rows have zero for both counts.

A known parent with no matching children returns an empty `nodes` array. A parent absent from the chosen hierarchy returns 404.

## GET /compare/locate

Query `base`, `head`, one required `entity` IRI, and `kind=class|property` (default `class`). 200 body `{paths: string[][]}`, up to ten paths of IRIs from a root to the entity. Head-side parents come first. Old paths can locate a move ghost. Locate uses the graph hierarchy independently of decisions and active filters. An entity absent from the chosen hierarchy returns 404.

## GET /compare/next

Query `base`, `head`, filters, `kind=class|property` (default `class`), optional `after` (1–32 lowercase hex characters), and optional `direction=next|prev` (default `next`).

200 body `{change: CompareItem | null, path: string[]}`. Navigation is depth-first preorder by case-insensitive label and IRI, with the normal compare order within a row. If several paths reach the same change, Next visits it once. Next visits the individual structural items of a move at a ghost path when an old parent is in scope and at the effective path otherwise. When the decision filter is unset, Next uses `undecided`. Use `needs_renewal` to step through live stale decisions and replacements. With no anchor, Next starts at the first match and Previous starts at the last match. An anchor can still be used after its decision changes. An unknown or out-of-scope anchor, or reaching the end in either direction, returns `{"change":null,"path":[]}`.

## GET /compare/decisions

Query `base`, `head`, optional `limit` (1–500, default 100), and optional `cursor` (32 lowercase hex characters).

200 body `{base, head, base_sha, head_sha, items, next_cursor}`. Each item contains the fields of `Mark` plus `change_id`, `base_sha`, `head_sha`, and `orphaned`. The stored row's `user_id` is a string for members and null for redacted readers (see Reader privacy), and its SHAs are the reviewed SHAs at the last write. `orphaned` is true when the change is absent and has no superseding link. The response SHAs are the current comparison, and `next_cursor` is the last ID on the page or null. The ledger is sorted by change ID.

## POST /compare/decisions/preview

Body `{base, head, base_sha, head_sha, decision, change_ids?, filters?, overwrite?}`. Supply exactly one of `change_ids` (1–500 IDs, each 1–32 lowercase hex characters) or `filters`. `overwrite` defaults to false. The decision is `accepted` or `rejected`, or `pending` for a filtered overwrite preview.

```ts
type AffectedMark = { change_id: string; iri: string; current_decision: Decision | null }
type ClosureMark = AffectedMark & { label: string }
type Orphan = {
  iri: string
  label: string
  change_ids: string[]
  added_in_draft: boolean
  descendant_count: number
  surviving_parents: string[]
  suggested_parents: { iri: string; label: string; reason: string }[]
}
type PreviewResponse = {
  will_change: number
  will_overwrite: number
  closure: ClosureMark[]
  reverses_rejections: ClosureMark[]
  overrides_acceptances: AffectedMark[]
  multi_parent_entities: number
  orphans: Orphan[]
  cascade: Cascade | null
}
type Cascade = {
  changes: number                                  // writes the reject_descendants cascade adds beyond the plan
  will_overwrite: { accepted: number; rejected: number }  // stored marks those writes replace
}
```

The 200 response describes the current plan and stores no marks. `will_change` counts all planned writes including closure. `will_overwrite` counts written marks previously accepted or rejected, including stale marks being replaced in the plan. `closure` lists items added to the write and preview-only incoming object-property assertions and `rdfs:seeAlso` links to rejected additions. Those incoming references retain their marks unless directly selected or rejected through their own subject. Apply still checks their declaration dependencies. `will_change`, `will_overwrite`, and `overrides_acceptances` count proposed writes only. `reverses_rejections` lists required rejected declarations for accept. `overrides_acceptances` lists accepted dependents affected by rejection, including edited acceptances. `current_decision` shows the stored decision or null when unmarked. `multi_parent_entities` counts distinct directly selected IRIs with more than one head parent.

An orphan has no surviving named `rdfs:subClassOf` parent. Rejection preview keeps surviving base links and unrejected draft links. Rejecting a move as a unit restores its base placement. A class with another surviving parent, or a class whose declaration is itself rejected, is absent from `orphans`. Accept preview checks which base and accepted draft links would enter the pull request. Detection includes changes outside the selection filter.

`cascade` reports what `orphan_policy: "reject_descendants"` would write beyond `will_change`. It is null when there are no orphans, when an orphan is an existing (not draft-added) class, or when the write is an acceptance. `cascade.changes` counts the extra changes. `cascade.will_overwrite.accepted` counts accepted marks the cascade would overturn, and `rejected` counts marks already rejected that the cascade rewrites without changing their decision. In a filtered preview, the top-level `will_overwrite` also includes decided move members introduced by the cascade. Those marks appear in both counts. A filtered preview with `overwrite: true` may use an undecided scope when the cascade would overturn accepted marks.

`change_ids` contains the live changes on the class in compare order. `added_in_draft` identifies an added declaration. `descendant_count` counts distinct named descendants in the draft hierarchy. `surviving_parents` is empty for every reported orphan. Suggestions list eligible parents of the rejected class first, ordered by IRI with reason `"parent of the rejected class"`, followed by eligible base parents of the orphan with reason `"parent in the base ontology"`. Duplicate suggestions appear once. An empty suggestion list requires an explicit replacement IRI.

## PUT /compare/decisions

Body `{base, head, base_sha, head_sha, decisions, reverse_rejections?, orphan_policy?, orphan_parent?, overwrite?}`. On PUT, `overwrite` (default false) only confirms a `reject_descendants` cascade that would overturn accepted marks. `decisions` contains 1–500 entries of `{change_id, decision, edited_value?, comment?}`. The ID is 1–32 lowercase hex characters. Use `pending` to clear a decision. `comment` is nullable and at most 4,000 characters. `edited_value` is nullable and at most 10,000 characters. An edit requires `accepted` and an added or changed label, definition, or annotation literal. Language and datatype are retained.

200 body `{updated: number, closure_applied: number, head_sha?: string}`. `updated` includes all writes, and `closure_applied` counts writes added by closure. `reverse_rejections` defaults to false. An explicit decision can renew a live stale mark. A superseded mark is historical and cannot be selected for a new mark.

## POST /compare/decisions/bulk

Body `{base, head, base_sha, head_sha, filters, decision, comment?, overwrite?, expected_count?, reverse_rejections?, orphan_policy?, orphan_parent?}`. Use `filters: {}` for the full comparison. `comment` has the same limits as PUT. `overwrite` and `reverse_rejections` default to false. `expected_count` is a nonnegative integer or null.

200 body `{updated: number, closure_applied: number, head_sha?: string}`. With no decision filter, the direct scope is undecided items. With `overwrite: false`, a decision filter still cannot select a decided mark for a direct write. To overwrite decided marks directly, set `overwrite: true`, include `accepted` or `rejected` in the decision filter, and send the preview's `will_overwrite` as `expected_count`. To explicitly renew stale decided items in a bulk scope, include `needs_renewal` and their stored decision value, and narrow by entity, subtree, or other filters as needed. The count is rechecked under the lock. A decided move partner pulled in by closure also requires overwrite, its decision value in the filter, and the correct count. An empty plan with valid overwrite confirmation returns zero counts.

PUT and bulk store direct marks and their closure in one database transaction. Acceptance includes required added declarations. Accepting an entity removal includes removals of statements owned by that entity, such as labels and property ranges. Reversing a rejected required change needs `reverse_rejections: true`. Rejection of an added declaration includes its statements and subclass links and can override an existing acceptance or edit even when the direct scope is undecided. Incoming object-property and see-also references described above are preview-only. Move partners receive the same decision. Closure can refresh a stale dependency when a new decision on a dependent requires it. It leaves superseded dependents historical and blocks a write that would require a superseded prerequisite or move partner.

### Orphan policies for PUT and bulk

When the locked plan reports orphans, a write without a policy returns 409 `{"detail":{"code":"orphans_need_decision","orphans":Orphan[],"cascade":Cascade|null}}` and changes neither marks nor refs. The client can cancel by making no write. The optional `orphan_parent` is an IRI and requires `"reparent"`.

| `orphan_policy` | Effect |
|---|---|
| `reject_descendants` | Rejects orphaned draft-added classes, their added descendants reachable through added classes, and the corresponding structural and subject changes. The cascade joins the same mark transaction. If a surviving existing class still needs a resolution, the request returns the orphan conflict. If the cascade would overturn an accepted mark, the write needs `overwrite: true` (PUT and bulk); otherwise it returns 409 `count_mismatch` and changes nothing. |
| `reparent` | Uses the explicit target for every orphan or the first suggestion for each orphan. Accepts the replacement placement and its declaration prerequisites. Keeps the rejected original link in the ledger. For a move, the rejected proposal may be removed from the draft to preserve the move as a unit. An already proposed replacement can be accepted in place, and a base link can be restored in the draft. |
| `leave_undecided` | Keeps the draft classes and their unmarked changes. Resets the orphan's accepted changes outside the rejection closure and move groups to pending. A class with no viable placement carries `needs_parent: true` on its Compare and Next items. The flag follows the comparison and clears when the class gets a viable parent or its declaration is rejected. |

A reparent write needs a separate mutable head branch. The target must be a surviving class in the project. Reparent refuses a rejected or removed target, a subclass cycle, or a replacement that would be excluded from apply. A newly authored link is a human `parent_added` change with an accepted mark. Existing dependency fingerprint rules still apply to other marks whose declaration context changes. The server checks the head with compare-and-swap and commits the marks in one transaction. On a detected write failure it rolls back the database and attempts to restore the branch if it still points to the failed commit. A successful reparent response includes the current `head_sha`. Use it for subsequent previews and writes.

Acceptance with no eligible named placement returns the same orphan conflict. Only `"reparent"` can resolve that conflict in the acceptance request. A reviewer can also cancel and submit a new acceptance that includes a viable draft parent link.

## POST /compare/apply

Body `{base, head, base_sha, head_sha, title?, description?}`. `title` is nullable and 1–500 characters when supplied. `description` is nullable and at most 20,000 characters. `base` must name a branch, and apply requires a project stored as Turtle.

201 for a new pull request, 200 for a reused or refreshed one. Both use this body.

```ts
type ApplyResponse = {
  branch: string
  commit_sha: string
  applied: number
  pull_request_number: number
  pull_request_id: string
  already_existed: boolean
  left_out: {
    undecided: number
    stale: number
    superseded: number
    dependency_left_out: number
    needs_parent: number
  }
}
```

Only eligible current acceptances are applied. `undecided` counts live unmarked and current pending items. `stale` and `superseded` count excluded acceptances, including historical marks. `dependency_left_out` counts current acceptances dropped because their declaration or another member of their move is ineligible. An accepted declaration removal removes its remaining statements. `needs_parent` counts distinct classes flagged for a missing viable placement or excluded from apply for lacking an eligible accepted or retained base parent. It can overlap the undecided count. Apply excludes parentless added classes and changes that require them, including accepted descendants that lose their only parent. If this leaves nothing to apply, the 422 detail is `{message: "No changes are eligible to apply", left_out: ApplyResponse["left_out"]}`. No pull request is created when all acceptances are excluded. The decision preview describes a proposed decision write. Exact apply exclusion counts are part of the successful apply response.

## POST /compare/revise

Body `{base, head, base_sha, head_sha, change_id}`. The ID is 1–32 lowercase hex characters. `head` must name a separate branch from both `base` and the project's default branch. The optional `X-BYO-API-Key` header is ephemeral.

The route runs role, model configuration and pricing, rate-limit, budget, and provider-key checks. It reserves budget before calling the model. Only added or changed literals of origin `ai` or `ai_edited` can be revised. The replacement keeps the predicate, language tag, and datatype. It is committed on the named head using the reviewed SHA and recorded with source `compare_revise`. The old mark's replacement link and new provenance are stored in the same database transaction. On a detected write failure, the server rolls back the database transaction and attempts to restore the branch if it still points to the failed revision.

200 body `{head_sha: string, change: CompareItem, supersedes: {change_id: string, decision: Decision | null}}`. `head_sha` is the new commit. The new item is AI-origin and starts unmarked. The top-level `supersedes` identifies the old item even when no mark exists or the old mark is pending. Nested `change.supersedes` includes the old edit when the old item was accepted or rejected.

## Error responses

FastAPI HTTP errors have a `detail` field. It is a string unless an object or validation array is shown below. The standard validation response is `{"detail":[{"type":string,"loc":[string|number,...],"msg":string,"input":any,...}]}`.

| Status | Routes and `detail` |
|---|---|
| 400 | Revise with no LLM config, no model selected, or invalid provider configuration. String detail. |
| 401 | Authentication required for preview and writes when credentials are missing or invalid. Missing credentials give `"Not authenticated"` in authenticated modes. |
| 402 | Revise with exhausted LLM budget. `"Daily spending cap reached for this project."` or `"Monthly LLM budget exhausted for this project."` |
| 403 | Inaccessible project, insufficient role, or unavailable LLM access. Compare write role check gives `"Must be an editor or higher to review"`. |
| 404 | Project absent or unavailable, project without ontology history, unresolved ref, or missing ontology file at a ref. Tree adds `"Unknown review tree parent"`, Locate adds `"Unknown review tree entity"`, and revise adds `"The change is absent from this comparison"`. |
| 409 | Preview or write saw moved refs. `{message, base_sha, head_sha}` carries the current SHAs. If a locked ref disappears, detail is `"A reviewed ref no longer exists"`. A revise CAS conflict can also return `"The compared refs moved."`. |
| 409 | Compare cursor scope, refs, or matching membership changed. Details are `"The comparison scope has changed; restart from the first page."`, `"The compared refs moved since the first page; restart from the first page."`, or `"The matching changes shifted since the first page; restart from the first page."`. |
| 409 | PUT or bulk needs to reverse rejected dependencies. Detail `{code:"closure_rejected", reverses_rejections:ClosureMark[]}`. |
| 409 | PUT or bulk needs an orphan policy. Detail `{code:"orphans_need_decision", orphans:Orphan[]}`. |
| 409 | Bulk overwrite count missing or wrong, or a decided move partner is outside the overwrite authorization. Detail `{code:"count_mismatch", will_overwrite:number}`. |
| 409 | `reject_descendants` would overturn accepted marks and `overwrite` is not true. Detail `{code:"count_mismatch", will_overwrite:number, cascade:Cascade}`. For bulk writes, `will_overwrite` includes decided move members introduced by the cascade. Read `cascade` for all marks it would overturn. Resend with `overwrite: true` and include the decision filter and count when required. |
| 409 | Decision preview, decision write, or revise would change a superseded mark. Detail `{code:"change_superseded", change_id:string, superseded_by:string}`. |
| 409 | Apply decision snapshot changed, materialization prerequisites fail, or the review branch head changed. String detail, including `"The decisions changed during apply"` for a ledger race. |
| 413 | Compare compute exceeds the source, changed-statement, or blank-node limits. List also caps serialized pages at 8 MiB, and Tree, Locate, and Next cap serialized responses at 8 MiB. String detail. |
| 422 | Request validation errors, potentially invalid RDF at a ref, invalid compare cursor, invalid decision ID or edit, or incompatible explicit decisions in a dependency or move group. Validation uses an array. Other failures use strings, including `"The cursor is not valid."`, `"The cursor belongs to different filters."`, and `"Overwrite requires a decided filter or a cascade that would overturn accepted marks"`. |
| 422 | Apply base is immutable, storage is non-Turtle, or there are no eligible acceptances. When missing prerequisites eliminate all otherwise current acceptances, detail is `{message:"Accept the new entities these changes need, or reject the changes.", missing_entity_changes:string[]}`. Otherwise no acceptances gives `"No changes are accepted"`. |
| 422 | Invalid reparent target or head. Detail `{code:"invalid_orphan_parent", message:string}`. |
| 422 | Revise head is immutable. Detail `"The head must be a branch"`. A base/default branch or ineligible change gives `{code:"not_revisable", message:string}`. |
| 429 | Revise hit the daily role limit. String detail. |
| 502 | Revise model failed or gave unusable output, including a duplicate literal or a previously marked change ID. Detail `{code:"model_failed", message:"The model did not return a usable replacement value."}`. |
| 503 | Revise pricing unavailable or draft write failed, reparent could not write the draft, or apply could not write the review branch. String detail. |

Unexpected failures can produce a generic 500. Apply also forwards errors from normal pull-request creation after rolling back an unsuccessful write.

## Recorded examples

These bodies come from a run against PostgreSQL 17 with the seed in `scripts/seed_compare_review_smoke.py`. Additive fields reflect the current contract. The orphan policy responses were recorded separately with the API's SQLite and bare Git fixtures. Commit IDs and SHAs vary per run.

Tree node (`GET /compare/tree?parent=http://example.test/Plant`, a pure move landing here):

```json
{"iri":"http://example.test/Dog","label":"Dog","entity_type":"class","status":"moved","moved_from":["http://example.test/Animal"],"moved_to":[],"has_children":false,"counts":{"matching":1,"undecided":1,"accepted":0,"rejected":0,"ai":0,"self_matching":1,"self_undecided":1,"self_accepted":0,"self_rejected":0,"self_ai":0,"needs_parent":0,"self_needs_parent":0}}
```

The old parent lists the same entity as a `moved_from` ghost with `moved_to: ["http://example.test/Plant"]` and zero counts.

`POST /compare/decisions/preview` (subtree accept):

```json
{"will_change":7,"will_overwrite":0,"closure":[],"reverses_rejections":[],"overrides_acceptances":[],"multi_parent_entities":0,"orphans":[]}
```

`POST /compare/decisions/bulk` and `PUT /compare/decisions`: `{"updated":7,"closure_applied":0}`.

Errors:

```json
{"detail":{"code":"count_mismatch","will_overwrite":7}}
{"detail":{"code":"closure_rejected","reverses_rejections":[{"change_id":"bb5af746c5f4c3f114bb4e463b5b0cf8","iri":"http://example.test/Cat","current_decision":"rejected","label":"Cat"}]}}
{"detail":{"code":"not_revisable","message":"Only added or changed AI literals can be revised."}}
{"detail":{"message":"The compared refs moved; reload the comparison before deciding.","base_sha":"...","head_sha":"..."}}
{"detail":"Unknown review tree entity"}
```

`POST /compare/apply`, first call (201) and repeat (200):

```json
{"branch":"review/draft-c529be1a","commit_sha":"68f1d38a3c24c904a1f6f1801ac37a63a8c34486","applied":8,"pull_request_number":1,"pull_request_id":"5f868b44-6124-45f1-8c3d-b6c02adc84a6","already_existed":false,"left_out":{"undecided":2,"stale":1,"superseded":0,"dependency_left_out":0,"needs_parent":0}}
```

The repeat returns the same body with `already_existed: true`.

`GET /compare/next` returns `{"change": CompareItem, "path": ["http://example.test/Root","http://example.test/Plant","http://example.test/Moss"]}`. `GET /compare/locate` returns `{"paths":[["http://example.test/Root","http://example.test/Plant","http://example.test/Dog"],["http://example.test/Root","http://example.test/Animal","http://example.test/Dog"]]}`.

### Cascade overwrite guard

Accepted `Parent` and `Child`, then rejected `Parent` with `reject_descendants`:

```json
PUT /compare/decisions  {"...":"...","decisions":[{"change_id":"<Parent declaration>","decision":"rejected"}],"orphan_policy":"reject_descendants"}
409 {"detail":{"code":"count_mismatch","will_overwrite":3,
    "cascade":{"changes":4,"will_overwrite":{"accepted":2,"rejected":0}}}}
```

The same body with `"overwrite": true` returns 200 and rejects the descendants. A bulk request with an undecided direct scope can also retry with just `"overwrite": true` when `reject_descendants` would overturn accepted marks. If the write would overwrite a decided move partner, use the matching decision filter and the preview's top-level `will_overwrite` as `expected_count`. The preview returns the same `cascade` object, so the dialog can warn before the write.

### Recorded orphan policy writes

Parent is under Contract, Child is under Parent, and Grandchild is under Child. Shared has Parent and Party as parents. Each example starts from the same unmarked draft. Add the field in the table to this common PUT body.

```json
{
  "base": "main",
  "head": "draft",
  "base_sha": "5a6483b57abd0c39ad63e7ba6b697bafb2075623",
  "head_sha": "a255865804d2e6f7939180f9eae1e97306c8d995",
  "decisions": [
    {
      "change_id": "8827728eaeb79a0c7746a16888cc5919",
      "decision": "rejected"
    }
  ]
}
```

| Policy in the request | Recorded 200 response |
|---|---|
| `"orphan_policy": "reject_descendants"` | `{"updated":8,"closure_applied":7}` |
| `"orphan_policy": "reparent"` | `{"updated":6,"closure_applied":5,"head_sha":"be338407a0b6e8992087c85e9b21140656e059d9"}` |
| `"orphan_policy": "leave_undecided"` | `{"updated":4,"closure_applied":3}` |

The reparent request omitted `orphan_parent` and used Contract. The follow-up compare showed Child's link to Parent rejected and its link to Contract accepted. The leave request showed Child with `needs_parent: true` and apply counted one class under `left_out.needs_parent` after an unrelated label was accepted.
