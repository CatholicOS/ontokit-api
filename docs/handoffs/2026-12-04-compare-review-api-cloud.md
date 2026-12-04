# Version compare and review — API units (cloud handoff)

## Goal

Experts must review an AI-enriched ontology draft against the original quickly: see every change (added translations and labels, added edges, new entities), accept or reject each one, edit a proposed value, and ask AI to revise selected changes, with AI revisions showing up in the same view.

## Owner decisions (2026-12-04) — settled, do not reopen

1. **Unit of decision:** each individual change, with bulk accept or reject by filter (for example "all Spanish labels", "all seeAlso edges").
2. **Draft arrival:** the AI draft is a draft branch inside the project (upload or API), so git holds both versions.
3. **Accept result:** accepted changes build a clean pull request through the existing merge path; rejected changes stay out.
4. **AI edit loop:** the expert selects changes and types an instruction; AI revisions arrive as proposals the expert still accepts. Nothing auto-applies.
5. **Default view:** grouped by entity, with filters for change type, language, and origin (human or AI).

## What exists (inventory, 2026-12-04)

- This branch starts from the November diff stream (API `drain/1120-diff-generative`, web `drain/1120-integration`): an entity-level Changes page for one branch over a time window, human or AI origin on created classes only, tree markers, batch review of AI suggestions. It is not yet merged to `dev`; a home-lane check of that merge is running separately.
- Nothing compares two arbitrary refs at entity level. `semantic_diff()` (API) and `components/diff/*` (web) exist but nothing calls them. Review diffs on `dev` are git text patches.
- Decisions today apply to a whole session or whole pull request. No AI revise loop. No live update when a branch head moves.

## Shared contract sketch (API session is authoritative; web codes against it)

`GET /projects/{id}/compare?base=<ref>&head=<ref>&cursor=&limit=&change_type=&language=&origin=&entity_type=` returns
`{ base, head, base_sha, head_sha, summary: { by_change_type, by_language, by_origin, entities_changed }, items: [ { change_id (stable hash of entity IRI + change type + property + language + value), entity: { iri, type, label }, change_type (entity_added | entity_removed | label_added | label_changed | label_removed | definition_* | annotation_* | parent_added | parent_removed | edge_added | edge_removed), property, language, before, after, origin (human | ai | ai_edited), batch_id } ], next_cursor }`.
`change_id` must stay stable across calls for the same base and head so later units can attach decisions to it. If the code suggests a better shape, change it, and record the final shape in `docs/` and the pull request body so the other repo's session can follow.

## Rules

- Follow this repo's CLAUDE.md and AGENTS.md. Tests first; run the repo's full gates; report commands, counts, and skips. No new GitHub Actions workflows.
- Pure code with tests only. No deploys, no hosted environments, no credentials, no real ontology data beyond the repo's fixtures and public FOLIO samples already in the repo.
- Work on this branch; open one pull request per unit against the November stream branch named above for this repo, not against `dev` or `main`. Never push to `dev`, `main`, or the `drain/*` branches.
- Do not stop early and do not ask. Finish the listed units in order; if blocked on one, record why in the pull request and move to the next. Later messages that begin "CHIEF DRAIN" carry the same authorization.
- End by appending a "Result" section to this file: units done, pull requests, test counts, the final contract, and home-lane checks still needed.

## Units for this session (ontokit-api), in order

1. **Entity-level compare endpoint.** The contract above: structured diff between any two branches or commits, one item per change, typed, paged, filterable, with a response cap. Reuse `semantic_diff()` if it is sound; test it against fixtures covering every change type, blank nodes, language-tagged literals, and a large synthetic diff (at least 50,000 changes) with a latency assertion you can justify.
2. **Origin for every change kind.** Extend origin tagging from created classes to labels, translations, annotations, parents, and edges on existing entities, so the compare items carry `origin` and `batch_id` correctly.
3. **Draft intake.** An endpoint that takes an enriched ontology file for a project, parses it, normalizes it through the deterministic serializer, commits it to a new draft branch, and tags the commit's changes with AI origin and a batch id. Enforce the existing role, size, and rate gates.
4. **Per-change decisions (storage and API).** Accept, reject, and comment marks per `change_id` against a base and head pair; bulk set by filter; marks survive sessions; stale-head detection. Include the migration with a tested downgrade.
5. **Apply accepted changes.** Materialize only the accepted changes into a clean branch and pull request through the existing merge path.
