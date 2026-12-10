---
title: Keep reverse see-also neighbors class-scoped
type: fix
date: 2026-12-10
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Keep reverse see-also neighbors class-scoped

## Goal Capsule

A class graph shows incoming see-also edges only from named OWL classes. The worker verifies upstream before implementation and leaves verified local commits for the orchestrator.

## Product Contract

### Summary

Apply one class check to both reverse see-also encodings and verify the results in a synthetic entity graph.

### Problem Frame

On `origin/dev`, `get_see_also_referrers` checks for `rdf:type owl:Class` only for restriction-based referrers. A property, individual, or untyped IRI with a direct `rdfs:seeAlso` link can therefore show up as an incoming graph neighbor.

### Requirements

- R1. Both reverse encodings accept only IRIs explicitly declared as `owl:Class`.
- R2. Each accepted class appears once, with direct referrers discovered before restriction referrers.
- R3. Outgoing traversal continues to accept IRI targets regardless of their type.

## Planning Contract

- KTD1. Put the IRI and class membership checks in the reverse helper's existing deduplication step. Both reverse encodings already pass through that step (R1–R2). The target helper is the source of outgoing results (R3).

## Implementation Units

### U1. Verify and enforce reverse class scope

- **Goal** — Enforce R1–R3 at the helper and entity graph boundaries.
- **Files** — `tests/unit/test_entity_graph_helpers.py`, `tests/unit/test_entity_graph.py`, and `ontokit/services/entity_graph_helpers.py`.
- **Approach** — Write the synthetic regressions first, confirm they fail on the existing helper, then apply KTD1. The helper test checks ordered results. The service test checks the edges and nodes visible to callers.
- **Test scenarios**
  - A target has a direct-only class referrer, a restriction-only class referrer, a class that uses both forms, and a property, individual, and untyped IRI using both forms. Reverse lookup returns the three classes once in discovery order.
  - A focus class has a class referrer using both forms and has outgoing links to non-class IRIs. The graph returns one incoming edge from the class and retains the direct and restriction-based outgoing edges.
- **Verification** — Both graph suites pass together.

## Verification Contract

Use the main checkout's installed Python with this worktree on `PYTHONPATH`. Run both graph suites with `--noconftest` and the cache plugin disabled. Before each commit, run the documented `pytest tests/ -v --cov=ontokit` suite offline and compare any failure with the worktree's starting commit.

## Definition of Done

The focused suites pass, the full-suite results include base evidence for any failures, and the worker records local commits and exact test results in the untracked report.
