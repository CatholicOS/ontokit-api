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
| `limit` | no | 1 to 500, default 100. This is the response cap. |
| `cursor` | no | The `next_cursor` from the previous page. At most 512 characters. |

Access follows project read access, the same check as `GET /revisions/diff`.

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
3. **`depends_on`** is new. It names the `entity_added` item that every other change on a new entity needs. When the expert rejects the entity, the web should reject its dependents with it. Changes on a removed entity carry no dependency, because applying `entity_removed` must remove the entity's remaining statements (Unit 5).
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

- **`GET /compare`** includes `decision` on each item: `{decision, edited_value, comment, user_id, updated_at, state, superseded_by, stale}`, or null. The repeatable `decision` filter also accepts `needs_renewal`, which selects live items with a stale mark or a `supersedes` field. `summary.needs_renewal` gives the count across the whole comparison. `summary.by_decision` keeps the existing accepted, rejected, pending, and undecided counts.
- **`PUT /compare/decisions`** takes `{base, head, base_sha, head_sha, decisions: [{change_id, decision, edited_value?, comment?}]}`, at most 500 entries.
  - `decision` is `accepted`, `rejected`, or `pending` (reset).
  - `edited_value` is replacement text for a label, definition, or annotation that is `_added` or `_changed`. It keeps the change's language and datatype and requires `accepted`.
- **`POST /compare/decisions/bulk`** takes `{base, head, base_sha, head_sha, filters: {change_type, language, origin, entity_type, decision}, decision, comment?}` and marks every matching change. It returns `{updated}`.
- **`GET /compare/decisions?base=&head=`** lists stored marks with the same `state` and `superseded_by` fields. `orphaned` flags missing changes with no explicit replacement.

A mark is `current` when its change still exists and its dependency fingerprint matches. The fingerprint covers the sorted change IDs on each new declaration the change depends on. Legacy null fingerprints are treated as empty. A missing change or changed fingerprint makes the mark `stale`. An explicit replacement makes it `superseded` and sets `superseded_by` to the new change ID. The replacement item carries `supersedes: {change_id, decision, edited_value}` when the previous proposal was accepted or rejected. The replacement needs its own decision. The original List view can still read the compatibility boolean `stale`, which is true for any non-current mark.

Both writes need editor or above. `base_sha` and `head_sha` are the commits the reviewer saw. If either ref has moved, the server stores nothing and answers 409 with the current SHAs. An unknown `change_id`, or an edit on a change that cannot take one, answers 422, and nothing in that request is stored.

With a `decision` filter, offset cursors can skip or repeat items when marks change between pages. Reload from the first page after deciding.

## Apply accepted changes

`POST /api/v1/projects/{project_id}/compare/apply` takes `{base, head, base_sha, head_sha, title?, description?}` and returns 201 for a new PR or 200 when reusing an existing PR. Both responses include `{branch, commit_sha, applied, pull_request_number, pull_request_id, already_existed, left_out}`.

The server starts from the base commit and applies current `accepted` changes whose declaration dependencies are also eligible, removals first and then additions. An addition copies its statement from the head, with blank-node structures included, or uses the reviewer's edited value. An accepted `entity_removed` removes every statement about the entity. The server serializes the result deterministically, commits it to `review/<head>-<8 hex>` from the base commit, and opens a pull request into `base` through the normal pull request service. Merge, locks, and change history follow the existing path. Rejected, pending, and undecided changes stay out. `left_out` counts unmarked and pending items under `undecided`, excluded acceptances under `stale` and `superseded` (including historical marks), and current acceptances dropped with an ineligible dependency under `dependency_left_out`.

| Code | When |
|---|---|
| 403 | The caller is below editor. |
| 409 | `base` or `head` moved since `base_sha` and `head_sha`, the decisions changed during apply, or materialization no longer matches the head. |
| 422 | No eligible acceptances, a base that is not a branch, or an ontology stored in a format other than Turtle. When missing dependencies exclude every eligible acceptance, `detail.missing_entity_changes` lists those IDs. |
| 503 | The review branch could not be created. If opening the pull request fails, the branch is removed and that error is returned. |

## Revise

`POST /api/v1/projects/{project_id}/compare/revise` takes `{base, head, base_sha, head_sha, change_id}`. The caller needs editor access, and `head` must name a branch. The route uses the same model configuration, rate limit, budget reservation, and optional `X-BYO-API-Key` header as suggestion generation.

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
| 409 | The cursor was issued for other commits: a ref moved. Restart from the first page. |
| 413 | More than 250,000 changed statements. |
| 422 | Bad parameters, a malformed cursor or one issued for other filters, or an ontology that does not parse. |

## Cost

The server computes each base and head commit pair once and keeps the last eight in memory. It allows two fresh computations per process at a time. On 2026-12-04, on a four-core container, a 55,000-item comparison took 2.0 to 2.4 s to compute, and a filtered page from the cached result took about 45 ms.
