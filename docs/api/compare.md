# Entity-level compare API

Status: built on `claude/compare-review-1204` (2026-12-04). This file is the authoritative contract; the web session codes against it.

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

Entity and subtree filters can be combined and are bound to the cursor. Subtrees place surviving entities under their head parents and removed entities under their base parents. A move's parent changes match under its old parents and its other changes follow the head hierarchy. The `undecided` filter includes unmarked changes and marks reset to `pending`. The explicit `pending` filter still selects reset marks.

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
      "depends_on": "7a2d..."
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
   - **Edited value:** an added value on a slot (entity, property, language) where the AI proposed something else reads `ai_edited`. This needs the AI's proposal to sit on the head branch, so it applies only when `head` is a branch name.
2. **`translation_records`:** an added literal equal to a non-rejected machine translation reads `ai`. Its `batch_id` is null, because translation records have no batch.
3. **`llm_generated_entities`:** a generated class's `entity_added` item, and the changes that depend on it, carry that class's origin.

Every other change reads `human`. The retention job purges statement proposals on the same schedule as generated entities (`LLM_GENERATED_ENTITY_RETENTION_DAYS`, default 365).

## Decisions

Reviewer marks key on the project, `base`, `head` (as the client names them, usually branch names), and `change_id`. They survive sessions and new commits on the head.

- **`GET /compare`** adds `decision` to each item: `{decision, edited_value, comment, user_id, updated_at, stale}`, or null. It adds `summary.by_decision`, which counts `accepted`, `rejected`, `pending`, and `undecided`, and a repeatable `decision` filter over the same four values. A mark's `stale` is true when it was made against an older head commit.
- **`PUT /compare/decisions`** takes `{base, head, base_sha, head_sha, decisions: [{change_id, decision, edited_value?, comment?}]}`, at most 500 entries.
  - `decision` is `accepted`, `rejected`, or `pending` (reset).
  - `edited_value` is replacement text for a label, definition, or annotation that is `_added` or `_changed`. It keeps the change's language and datatype and requires `accepted`.
- **`POST /compare/decisions/preview`** takes `{base, head, base_sha, head_sha, decision, change_ids?, filters?, overwrite?}`. Supply exactly one of up to 500 explicit IDs or the same filters as `GET /compare`. Preview returns `will_change` (all marks the write would store), `will_overwrite` (accepted or rejected marks it would replace), `closure`, `reverses_rejections`, `overrides_acceptances`, and `multi_parent_entities` (the number of directly matched entities with more than one head parent). The first two lists hold `{change_id, iri, label, current_decision}`; `overrides_acceptances` omits the label. An unmarked change has `current_decision: null`. Preview stores nothing.
- **`POST /compare/decisions/bulk`** takes `{base, head, base_sha, head_sha, filters, decision, comment?, overwrite?, expected_count?, reverse_rejections?}`. By default it selects only matching undecided changes, including marks reset to `pending`. To replace decided marks in the filter, set `overwrite: true`, include `accepted` or `rejected` in `filters.decision`, and pass the preview's `will_overwrite` as `expected_count`. A missing or mismatched count returns 409 with `detail.code: "count_mismatch"` and `detail.will_overwrite`. List view can clear decisions using `decision: "pending"` in filtered overwrite preview and bulk.
- **PUT and bulk responses** return `{updated, closure_applied}`. Both writes store the closure and the selected decisions in the same transaction. Accepting changes also accepts required declarations. Rejecting an added entity also rejects its dependents, including edited acceptances. Move halves receive the same decision, including on reset. A write that needs to accept a rejected dependency returns 409 with `detail.code: "closure_rejected"` and `detail.reverses_rejections` unless the client passes `reverse_rejections: true`.
- **`GET /compare/decisions?base=&head=`** lists every stored mark with `stale` and `orphaned`. A mark is orphaned when its change no longer exists between base and head.

Preview and both decision writes need editor or above. `base_sha` and `head_sha` are the commits the reviewer saw. If either ref has moved, the server stores nothing and answers 409 with the current SHAs. An unknown `change_id`, or an edit on a change that cannot take one, answers 422, and nothing in that request is stored.

With a `decision` filter, offset cursors can skip or repeat items when marks change between pages. Reload from the first page after deciding.

## Tree

All three routes use the same project read access, `base` and `head` refs as `GET /compare`. Their `kind` is `class` by default or `property` for the subproperty hierarchy.

- **`GET /compare/tree`** takes the compare filters and an optional `parent` IRI. It returns `{base_sha, head_sha, parent, nodes, unplaced?}`. Omit `parent` to list roots. A parent outside the chosen hierarchy returns 404.
- **`GET /compare/locate`** takes one `entity` IRI and returns `{paths}`. It returns up to ten root-to-entity IRI paths, preferring head-side parent links, or 404 if the entity is absent from the chosen hierarchy.
- **`GET /compare/next`** takes the compare filters, optional `after` change ID, and `direction` (`next` by default or `prev`). It returns `{change, path}` in depth-first, label-sorted tree order, with each entity's changes in the usual compare order. When the `decision` filter is omitted, it selects undecided changes, including pending marks. An anchor remains valid when its decision changes. Without an anchor, next starts at the first match and prev at the last. At either end or with an unknown anchor, it returns `{change: null, path: []}`.

A tree node has `iri`, `label`, `entity_type`, `status` (`added`, `removed`, `changed`, `moved`, `moved_from`, or `unchanged`), `moved_from` and `moved_to` IRI lists, `has_children`, and `counts`. The counts are `matching` and `undecided` for the subtree and `self_matching` and `self_undecided` for the row. The response shows only rows with matching changes in their subtree and counts a shared descendant once per subtree. A removed entity uses its base parent links. A move ghost under an old parent holds both structural changes and has no children. Changes to other fields follow the moved entity under its head parents. An empty parent list is represented by `[]`.

At the roots only, `unplaced` holds `matching` and `undecided` counts for anonymous axioms and other changes with no class or property placement. Individuals use the List view's entity-type filter.

## Apply accepted changes

`POST /api/v1/projects/{project_id}/compare/apply` takes `{base, head, base_sha, head_sha, title?, description?}` and returns 201 with `{branch, commit_sha, applied, pull_request_number, pull_request_id}`.

The server starts from the base commit and applies every `accepted` change, removals first and then additions. An addition copies its statement from the head, with blank-node structures included, or uses the reviewer's edited value. An accepted `entity_removed` removes every statement about the entity. The server serializes the result deterministically, commits it to `review/<head>-<8 hex>` from the base commit, and opens a pull request into `base` through the normal pull request service. Merge, locks, and change history follow the existing path. Rejected, pending, and undecided changes stay out.

| Code | When |
|---|---|
| 403 | The caller is below editor. |
| 409 | `base` or `head` moved since `base_sha` and `head_sha`, or an accepted change no longer matches the head. |
| 422 | No accepted changes; `base` is not a branch; the project is not stored as Turtle; or an accepted change depends on an `entity_added` that is not accepted (`detail.missing_entity_changes` lists those IDs). |
| 503 | The review branch could not be created. If opening the pull request fails, the branch is removed and that error is returned. |

## Draft intake

`POST /api/v1/projects/{project_id}/drafts` takes a multipart upload.

| Field | Required | Notes |
|---|---|---|
| `file` | yes | Turtle, RDF/XML, OWL/XML (`.owl`, `.rdf`, `.xml`, `.owx`), N3, N-Triples, or JSON-LD. Same size limit as project import. |
| `name` | no | Short label for the branch name. At most 80 characters. |
| `base` | no | Branch to draft from; default branch if omitted. |
| `model` | no | Name of the model that produced the draft, stored with each proposal. |

The server parses the file, normalizes it through the deterministic Turtle serializer, and commits it to `draft/<name>-<first 8 hex of batch_id>`. It records every added and removed statement under one `batch_id`, and returns:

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
| 409 | A ref moved or the entity/subtree scope changed. Restart from the first page. |
| 413 | More than 250,000 changed statements. |
| 422 | Bad parameters, a malformed cursor or one issued for different non-scope filters, or an ontology that does not parse. |

## Cost

The server computes each base and head commit pair once and keeps the last eight in memory. It allows two fresh computations per process at a time. On 2026-12-04, on a four-core container, a 55,000-item comparison took 2.0 to 2.4 s to compute, and a filtered page from the cached result took about 45 ms.
