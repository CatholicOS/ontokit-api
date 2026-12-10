---
title: Close Entity Removals and Confirm Bulk Cascades - Plan
type: fix
date: 2026-12-10
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Close Entity Removals and Confirm Bulk Cascades - Plan

## Goal Capsule

Make declaration-only removal acceptance show and store the removal of the entity's own statements. Let a bulk reviewer confirm an orphan cascade by retrying with `overwrite: true`.

## Product Contract

The December 5 drain handoff records both defects. At `52be7828`, planner acceptance follows added declaration dependencies, and bulk rejects unfiltered overwrite before it examines the orphan cascade.

- R1. Accepting a removed declaration includes its live, same-subject removal changes. Previously rejected removals require the existing reversal confirmation. Superseded marks stay historical.
- R2. An undecided bulk scope may confirm a `reject_descendants` cascade that would overturn accepted marks. Before confirmation, return the existing cascade conflict and write nothing.
- R3. Direct overwrites and decided move partners still require the appropriate decision filter and an exact `expected_count`.

## Planning Contract

- KTD1. Expand removals through the shared planner so preview displays the same marks the decision route stores for apply.
- KTD2. Resolve cascade authorization from the marks loaded under both branch locks. Keep direct selection and its count check tied to the decided filter.

## Implementation Units

- U1. Add synthetic regressions to `tests/unit/test_compare_decision_closure.py` and `tests/unit/test_compare_apply.py` first. Select only the declaration of a class or object property. Verify owned labels, restrictions, or ranges are removed, unrelated subjects are preserved, and rejected and superseded marks follow R1. Implement the closure in `ontokit/services/compare_decision_closure.py`.
- U2. Add async route regressions in `tests/unit/test_compare_bulk_cascade.py` first. Use a draft-added parent and an accepted orphan descendant. Assert a zero-write conflict, a successful confirmation under lock, rejection of a bare overwrite without a qualifying cascade, and rejection of a wrong direct count. Update `ontokit/api/routes/compare.py` and align the examples in `docs/api/compare-review-tree-contract.md`.

## Verification Contract

Run the focused tests before and after each fix with the installed Python 3.13 environment. Before each commit run `python -m pytest tests/ -v --cov=ontokit` with the same interpreter and record the counts and any offline limits. Run lint checks on changed Python files.

## Review fixes

- Count decided move members introduced by a bulk orphan cascade in the preview's overwrite confirmation. Recompute that count from the cascade plan under both branch locks before writing. Test another reviewer accepting the move between preview and retry.
- Use the same decision-filter rules for direct selections in preview and bulk write. Test preview and confirmation against the same undecided scope with an accepted orphan.
- Preserve the declaration-removal behavior. The [review tree contract](../api/compare-review-tree-contract.md) requires move partners to receive the same decision. Accepting the owned parent removal therefore also accepts its paired parent addition, with the existing reversal confirmation for a rejected dependency.

## Definition of Done

Both fixes and their regressions are in focused local commits. The untracked worker report records the commit tips, exact verification commands and results, and any checks the orchestrator still owns.
