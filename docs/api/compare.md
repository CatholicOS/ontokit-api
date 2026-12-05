# Entity-level compare API

For the client request and response contract, see [Compare review API contract](compare-review-tree-contract.md).

## Request

`GET /api/v1/projects/{project_id}/compare`

| Parameter | Required | Notes |
|---|---|---|
| `base` | yes | Branch name or commit hash. At most 255 characters, no NUL. |
| `head` | yes | Branch name or commit hash. Same limits. |
| `change_type` | no | Repeatable. One of the change types below. At most 50 values. |
| `language` | no | Repeatable. Matched case-insensitively against the literal's language tag. Items without a tag never match. At most 50 values. |
| `origin` | no | Repeatable. `human`, `ai`, or `ai_edited`. |
| `entity_type` | no | Repeatable. `class`, `object_property`, `datatype_property`, `annotation_property`, `property`, `individual`, or `axiom`. |
| `entity` | no | Repeatable entity IRI, at most 50. |
| `subtree` | no | One IRI. Includes distinct descendants in the class or property hierarchy. An unknown IRI matches nothing. |
| `limit` | no | 1 to 500, default 100. This is the response cap. |
| `cursor` | no | The `next_cursor` from the previous page. At most 512 characters. |

Access follows project read access, the same check as `GET /revisions/diff`.

Entity and subtree filters can be combined and are bound to the cursor. Subtrees place surviving entities under their head parents and removed entities under their base parents. A move's parent changes match under its old parents and its other changes follow the head hierarchy. The `undecided` filter includes unmarked changes and marks reset to `pending`. The explicit `pending` filter selects current reset marks. The `needs_renewal` filter selects live items with stale marks or replacement history.

## Response

```json
{
  "base": "main",
  "head": "draft/ai-2026-12-04",
  "base_sha": "3f1c...",
  "head_sha": "9ab0...",
  "summary": {
    "by_change_type": {"entity_added": 1, "label_added": 3},
    "by_language": {"en": 1, "es": 2},
    "by_origin": {"ai": 3, "human": 1},
    "entities_changed": 3,
    "total_changes": 4
  },
  "total": 4,
  "items": [
    {
      "change_id": "1d0f5c0b8e3a4f6a9c2b7d1e0f3a5b6c",
      "entity": {"iri": "http://example.org/onto#Lease", "type": "class", "label": "Lease"},
      "change_type": "label_added",
      "property": "http://www.w3.org/2000/01/rdf-schema#label",
      "language": "es",
      "before": null,
      "after": {"kind": "literal", "value": "Arrendamiento", "language": "es", "datatype": null},
      "origin": "ai",
      "batch_id": "6c1e...",
      "depends_on": "7a2d...",
      "needs_parent": true
    }
  ],
  "next_cursor": null
}
```

## Changes to the handoff sketch

1. **`before` and `after` are objects**, not strings: `{kind, value, language, datatype}`. `kind` is `literal`, `iri`, or `blank`. A blank value is a canonical rendering of the anonymous structure, such as a restriction or a list, so the web can show it and the API can match it later.
2. **`axiom_added` and `axiom_removed`** are new change types. They cover anonymous axioms that no named entity refers to, such as `owl:AllDisjointClasses`. Their entity IRI is `urn:ontokit:axiom:<hash>`, their type is `axiom`, and their `property` is empty.
3. **`depends_on`** is new. It names the `entity_added` item that every other change on a new entity needs. The API applies dependency closure when the reviewer accepts or rejects a change. Changes on a removed entity carry no dependency, because applying `entity_removed` must remove the entity's remaining statements (Unit 5).
4. **`total`** counts the items that match the filters. `summary` always covers the whole comparison, so filter chips can show counts.
5. **`summary.total_changes`** is new.

## Change types

`entity_added`, `entity_removed`, `label_*`, `definition_*`, `annotation_*` (each `_added`, `_changed`, `_removed`), `parent_added`, `parent_removed`, `edge_added`, `edge_removed`, `axiom_added`, `axiom_removed`.

- **Label**: `rdfs:label`, `skos:prefLabel`, `skos:altLabel`, `dcterms:title`, `dc:title` with a literal value.
- **Definition**: `skos:definition` or `IAO_0000115` with a literal value.
- **Annotation**: any other predicate with a literal value.
- **Parent**: `rdfs:subClassOf` or `rdfs:subPropertyOf` to a named IRI.
- **Edge**: every other statement whose value is an IRI or blank node. A restriction on `rdfs:subClassOf` is an edge, and so is an extra `rdf:type`.
- **Entity**: a declaration (`owl:Class`, `rdfs:Class`, `owl:ObjectProperty`, `owl:DatatypeProperty`, `owl:AnnotationProperty`, `rdf:Property`, `owl:NamedIndividual`) of an IRI that the other side never declares.
- **`*_changed`**: exactly one removed and one added literal on the same entity, property, and language. Any other combination stays as separate added and removed items.

## Stability and ordering

- `change_id` is the first 32 hex characters of SHA-256 over the entity IRI, change type, property, language, and the full before and after values. The same base and head commits always produce the same IDs, whatever the serialization order or blank-node labels.
- Items are grouped by entity, then sorted by change type, property, language, and ID. Entities are ordered by display label, which is the English `rdfs:label`, then any `rdfs:label`, then `skos:prefLabel`, then the local name.

## Origin

Each item's `origin` and `batch_id` come from three ledgers, checked in order:

1. **`ai_proposed_statements`** holds one row per statement an AI run proposed. Unit 3's draft intake writes it, and `StatementOriginService.record` writes it for any later caller.
   - **Exact match:** an item whose statement matches a row reads `ai`, with that row's batch. This covers both additions and removals.
   - **Reviewer placement:** an exact match with source `compare_reparent` reads `human` with a null batch ID.
   - **Edited value:** an added value on a slot (entity, property, language) where the AI proposed something else reads `ai_edited`. This needs the AI's proposal to sit on the head branch, so it applies only when `head` is a branch name.
2. **`translation_records`:** an added literal equal to a non-rejected machine translation reads `ai`. Its `batch_id` is null, because translation records have no batch.
3. **`llm_generated_entities`:** a generated class's `entity_added` item, and the changes that depend on it, carry that class's origin.

Every other change reads `human`. The retention job purges statement proposals on the same schedule as generated entities (`LLM_GENERATED_ENTITY_RETENTION_DAYS`, default 365).

## Decisions

Reviewer marks key on the project, `base`, `head` (as the client names them, usually branch names), and `change_id`. They survive sessions and new commits on the head.

- **`GET /compare`** includes `decision` on each item: `{decision, edited_value, comment, user_id, updated_at, state, superseded_by}`, or null. Signed-out and non-member readers receive `comment` and `user_id` as null; see the contract's Reader privacy section. The repeatable `decision` filter also accepts `needs_renewal`, which selects live items with a stale mark or a `supersedes` field. `summary.needs_renewal` gives the count across the whole comparison. `summary.by_decision` keeps the existing accepted, rejected, pending, and undecided counts.
- **`PUT /compare/decisions`** takes `{base, head, base_sha, head_sha, decisions: [{change_id, decision, edited_value?, comment?}], reverse_rejections?, orphan_policy?, orphan_parent?}`, at most 500 entries.
  - `decision` is `accepted`, `rejected`, or `pending` (reset).
  - `edited_value` is replacement text for a label, definition, or annotation that is `_added` or `_changed`. It keeps the change's language and datatype and requires `accepted`.
- **`POST /compare/decisions/preview`** takes `{base, head, base_sha, head_sha, decision, change_ids?, filters?, overwrite?}`. Supply exactly one of up to 500 explicit IDs or the same filters as `GET /compare`. Preview returns `will_change` (all marks the write would store), `will_overwrite` (accepted or rejected marks it would replace), `closure`, `reverses_rejections`, `overrides_acceptances`, `orphans`, and `multi_parent_entities` (the number of directly matched entities with more than one head parent). The first two lists hold `{change_id, iri, label, current_decision}`; `overrides_acceptances` omits the label. An unmarked change has `current_decision: null`. Preview stores nothing.
- **`POST /compare/decisions/bulk`** takes `{base, head, base_sha, head_sha, filters, decision, comment?, overwrite?, expected_count?, reverse_rejections?, orphan_policy?, orphan_parent?}`. By default it selects only matching undecided changes, including marks reset to `pending`. To replace decided marks in the filter, set `overwrite: true`, include `accepted` or `rejected` in `filters.decision`, and pass the preview's `will_overwrite` as `expected_count`. A missing or mismatched count returns 409 with `detail.code: "count_mismatch"` and `detail.will_overwrite`. List view can clear decisions using `decision: "pending"` in filtered overwrite preview and bulk.
- **PUT and bulk responses** return `{updated: number, closure_applied: number, head_sha?: string}`. Both writes store the closure and the selected decisions in the same transaction. A decided move partner requires the same bulk overwrite confirmation as a directly selected mark. Accepting changes also accepts required declarations. Rejecting an added entity also rejects its statements and subclass links, including edited acceptances. Preview lists incoming object-property assertions and see-also links in closure. Their stored marks are independent unless selected through their own subject or directly by the reviewer. Move halves receive the same decision, including on reset. Superseded marks stay historical. A write that needs to accept a rejected dependency returns 409 with `detail.code: "closure_rejected"` and `detail.reverses_rejections` unless the client passes `reverse_rejections: true`.
- **`GET /compare/decisions?base=&head=`** lists stored marks with the same `state` and `superseded_by` fields. `orphaned` flags missing changes with no explicit replacement.

A mark is `current` when its change still exists and its dependency fingerprint matches. The fingerprint covers the sorted change IDs on each new declaration the change depends on. Legacy null fingerprints are treated as empty. A missing change or changed fingerprint makes the mark `stale`. An explicit replacement makes it `superseded` and sets `superseded_by` to the new change ID. The replacement item carries `supersedes: {change_id, decision, edited_value}` when the previous proposal was accepted or rejected. The replacement needs its own decision. The List view reads `state` to distinguish stale and superseded marks.

Preview and both decision writes need editor or above. `base_sha` and `head_sha` are the commits the reviewer saw. If either ref has moved, the server stores nothing and answers 409 with the current SHAs. An unknown `change_id`, or an edit on a change that cannot take one, answers 422, and nothing in that request is stored.

A cursor is scoped to the project and ref names even when the SHAs match. With a decision or origin filter, a membership change invalidates the cursor. Reload from the first page after a 409.

### Reviewing orphans

The additional preview field has this shape.

```ts
type Orphan = {
  iri: string
  label: string
  change_ids: string[]
  added_in_draft: boolean
  descendant_count: number
  surviving_parents: string[]
  suggested_parents: { iri: string; label: string; reason: string }[]
}
type OrphanPreviewFields = { orphans: Orphan[] }
```

Rejection checks retained base parent links and unrejected draft links across the comparison. A class with another parent or a move that returns to its base placement is excluded from the list. Suggestions put the rejected class's parents before the orphan's base parents.

PUT and bulk return 409 `{"detail":{"code":"orphans_need_decision","orphans":[...]}}` without a write when a policy is required. Use `reject_descendants` to reject the orphaned draft additions and their added subtrees in the same transaction. Use `reparent` to accept a replacement subclass link while keeping the rejected original in the ledger. Its `orphan_parent` can override the first suggestion and has to be a surviving in-project class that does not create a cycle. Reparenting returns the current `head_sha`. Use `leave_undecided` to retain the children for review. Compare and Next expose `needs_parent: boolean` on their change items.

The same 409 protects accepting a class without an eligible named parent link. Reparent or cancel the request. Apply also excludes parentless added classes with historical acceptances.

These 200 responses were recorded with a PUT rejection of Parent in the bare Git and SQLite fixture. Child had only Parent and Grandchild was under Child. Shared retained Party as a second parent. The contract includes the common request body. [Recorded policy examples](compare-review-tree-contract.md#recorded-orphan-policy-writes)

| Policy in the request | Recorded response |
|---|---|
| `"orphan_policy": "reject_descendants"` | `{"updated":8,"closure_applied":7}` |
| `"orphan_policy": "reparent"` | `{"updated":6,"closure_applied":5,"head_sha":"be338407a0b6e8992087c85e9b21140656e059d9"}` |
| `"orphan_policy": "leave_undecided"` | `{"updated":4,"closure_applied":3}` |

## Tree

All three routes use the same project read access, `base` and `head` refs as `GET /compare`. Their `kind` is `class` by default or `property` for the subproperty hierarchy.

- **`GET /compare/tree`** takes the compare filters and an optional `parent` IRI. It returns `{base_sha, head_sha, parent, nodes, unplaced?}`. Omit `parent` to list roots. A parent outside the chosen hierarchy returns 404.
- **`GET /compare/locate`** takes one `entity` IRI and returns `{paths}`. It returns up to ten root-to-entity IRI paths, preferring head-side parent links, or 404 if the entity is absent from the chosen hierarchy.
- **`GET /compare/next`** takes the compare filters, optional `after` change ID, and `direction` (`next` by default or `prev`). It returns `{change, path}` in depth-first, label-sorted tree order, with each entity's changes in the usual compare order. When the `decision` filter is omitted, it selects undecided changes, including pending marks. An anchor remains valid when its decision changes. Without an anchor, next starts at the first match and prev at the last. At either end or with an unknown anchor, it returns `{change: null, path: []}`.

A tree node has `iri`, `label`, `entity_type`, `status` (`added`, `removed`, `changed`, `moved`, `moved_from`, or `unchanged`), `moved_from` and `moved_to` IRI lists, `has_children`, and `counts`. The subtree counts are `matching`, `undecided`, `accepted`, `rejected`, and `ai`. The row counts are `self_matching`, `self_undecided`, `self_accepted`, `self_rejected`, and `self_ai`. `needs_parent` counts flagged classes with a matching change in the subtree and `self_needs_parent` is the count on that row. AI counts include matching `ai` and `ai_edited` changes. Decision counts use current marks and treat unmarked items and current pending marks as undecided.

The tree includes matching rows and their ancestors and counts a shared descendant once per subtree. A removed entity uses its base parent links. A matching move appears as `moved` under its head parents and as a terminal `moved_from` ghost under each old parent in scope. The ghost has zero counts. The structural changes count together as one decision unit at the head placement. Subtree filters can still select those structural items through an old parent or the moved entity. An empty parent list is represented by `[]`.

At the roots only, `unplaced` holds `matching` and `undecided` counts for anonymous axioms and other changes with no class or property placement. Individuals use the List view's entity-type filter.

## Apply accepted changes

`POST /api/v1/projects/{project_id}/compare/apply` takes `{base, head, base_sha, head_sha, title?, description?}` and returns 201 for a new PR or 200 when reusing an existing PR. Both responses include `{branch, commit_sha, applied, pull_request_number, pull_request_id, already_existed, left_out}`.

The server starts from the base commit and applies current `accepted` changes whose declaration dependencies are also eligible, removals first and then additions. An addition copies its statement from the head, with blank-node structures included, or uses the reviewer's edited value. An accepted `entity_removed` removes every statement about the entity. The server serializes the result deterministically, commits it to `review/<head>-<8 hex>` from the base commit, and opens a pull request into `base` through the normal pull request service. Merge, locks, and change history follow the existing path. Rejected, pending, and undecided changes stay out. `left_out` counts unmarked and pending items under `undecided`, excluded acceptances under `stale` and `superseded` (including historical marks), and current acceptances dropped with an ineligible dependency under `dependency_left_out`. `left_out.needs_parent` gives the count of distinct classes flagged or excluded for missing an eligible named parent. When no changes are eligible and this count is positive, the 422 body reports `{detail: {message: "No changes are eligible to apply", left_out}}`. The caller owns the new review branch, so an editor can delete it like any branch they created.

| Code | When |
|---|---|
| 403 | The caller is below editor. |
| 409 | `base` or `head` moved since `base_sha` and `head_sha`, the decisions changed during apply, materialization no longer matches the head, or an accepted change refers to a blank structure the base holds more than once, so the server cannot tell which copy it means. |
| 413 | The applied ontology would exceed the 50 MiB review limit. Nothing is written. |
| 422 | No eligible acceptances, a base that is not a branch, or an ontology stored in a format other than Turtle. When missing dependencies exclude every eligible acceptance, `detail.missing_entity_changes` lists those IDs. |
| 503 | The review branch could not be created. If opening the pull request fails, the branch is removed and that error is returned. |

## Revise

`POST /api/v1/projects/{project_id}/compare/revise` takes `{base, head, base_sha, head_sha, change_id}`. The caller needs editor access, and `head` must name a branch separate from the base and the default branch. The route uses the same model configuration, rate limit, budget reservation, and optional `X-BYO-API-Key` header as suggestion generation.

The model proposes one replacement for an added or changed literal of origin `ai` or `ai_edited`. The replacement keeps the predicate, language tag, and datatype and commits to the draft branch. Its provenance has source `compare_revise`. A revision carries forward the old decision as history and starts the new proposal undecided.

The 200 response is `{head_sha, change, supersedes: {change_id, decision}}`. `head_sha` is the new draft head. `supersedes.decision` is null when the old proposal had no mark. When the previous decision was accepted or rejected, `change.supersedes` also includes its edited value. Reload or invalidate compare data using the new head SHA before further writes.

| Code | When |
|---|---|
| 400 | Missing model configuration or invalid provider configuration. |
| 402 | The project budget or daily spending cap is exhausted. |
| 403 | The caller cannot revise proposals or use LLM features. |
| 404 | The change is absent from the comparison. |
| 409 | A reviewed ref moved. Use the fresh SHAs in the ref conflict response. |
| 422 | The head is immutable, or `detail.code` is `not_revisable` for a human or structural change. |
| 429 | The daily role-based rate limit was reached. |
| 502 | `detail.code` is `model_failed`. The output is unusable, including an existing value or a previously marked proposal ID. The draft and proposal ledger are unchanged. |
| 503 | Pricing is unavailable or the revision could not be saved. |

## Draft intake

`POST /api/v1/projects/{project_id}/drafts` takes a multipart upload.

| Field | Required | Notes |
|---|---|---|
| `file` | yes | Turtle, RDF/XML, OWL/XML (`.owl`, `.rdf`, `.xml`, `.owx`), N3, N-Triples, or JSON-LD. Same size limit as project import. |
| `name` | no | Short label for the branch name. At most 80 characters. |
| `base` | no | Branch to draft from; default branch if omitted. |
| `model` | no | Name of the model that produced the draft, stored with each proposal. |

The server parses the file, normalizes it through the deterministic Turtle serializer, and commits it to `draft/<name>-<first 8 hex of batch_id>`. It records every added and removed statement under one `batch_id`, records the caller as the branch's owner, and returns:

```json
{"branch": "draft/spanish-labels-1a2b3c4d", "base": "main", "base_sha": "…", "head_sha": "…",
 "batch_id": "1a2b3c4d-…", "changes": 4, "statements_recorded": 5,
 "compare_url": "/api/v1/projects/{id}/compare?base=main&head=draft%2Fspanish-labels-1a2b3c4d"}
```

| Code | When |
|---|---|
| 403 | The caller is below editor. |
| 404 | Unknown project or no history. |
| 413 | The file exceeds the import limit, or the draft changes more than 250,000 statements. |
| 422 | Unsupported or unparsable file, empty file, unknown base branch, a draft identical to the base, or a project not stored as Turtle. |
| 429 | The role's daily AI limit is spent. One intake counts as one call. |
| 503 | The commit or ledger write failed. The branch is removed again. |

## Errors

| Code | When |
|---|---|
| 404 | Unknown project, no history, an unresolvable ref, or no ontology file at a ref. |
| 409 | A ref moved or the project, ref-name, entity, or subtree scope changed. Restart from the first page. |
| 413 | More than 250,000 changed statements, or a blank structure past the depth or size limit. |
| 422 | Bad parameters, a malformed cursor or one issued for different non-scope filters, an ontology that does not parse, or a blank-node structure the server cannot match (see below). |

The server matches blank nodes by content. It answers 422 when it cannot pin a change to one structure: a change to repeated identical blank structures, a change to a blank-node loop that no named entity reaches, or any loop reached from a named entity. It treats an unreached loop as unchanged only after it proves the match node by node; a loop over 500 blank nodes, or one too symmetric to prove within a few tries, answers 422 even when unchanged. It answers 413 for a blank structure deeper than 200 levels or larger than 1 MiB once rendered. Unchanged repeated structures and unchanged unreached loops compare normally and survive apply.

## Cost

The server computes each base and head commit pair once and keeps the last eight in memory. It allows two fresh computations per process at a time. On 2026-12-04, on a four-core container, a 55,000-item comparison took 2.0 to 2.4 s to compute, and a filtered page from the cached result took about 45 ms.
