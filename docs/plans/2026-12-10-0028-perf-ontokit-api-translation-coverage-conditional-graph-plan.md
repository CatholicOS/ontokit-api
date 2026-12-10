---
title: Conditional Translation Coverage Graph Loading - Plan
type: perf
date: 2026-12-10
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Conditional Translation Coverage Graph Loading - Plan

## Goal Capsule

Make bulk translation coverage and missing-literal requests cheaper for projects with only provisional translations. Preserve branch provenance checks for verified translations. The worker owns implementation, offline verification, and local commits. Stop if the change is already present upstream.

## Product Contract

### Problem Frame

Bulk requests parse the full ontology after loading translation rows even when no record can consult graph provenance. The backfill caller's explicit graph read also loads coverage rows it discards.

### Requirements

- R1. Skip branch graph reads in coverage and missing-literal requests when the loaded records contain no verified record.
- R2. Continue checking the branch graph for matching provenance digests when verified records are present.
- R3. An explicit `branch_graph()` call returns the requested branch's current ontology and only queries persistence for ontology path resolution.

## Planning Contract

Follow the verified-state check in `TranslationCoverageService._load_entity()` (commit `fd52eff6`). Keep the shared bulk loader for coverage and missing literals, and let the explicit graph entry point call the existing branch reader directly. The reader already resolves the ontology path and reads and parses the file through `asyncio.to_thread`.

## Implementation Units

### U1. Exercise and gate bulk provenance loading

- Covers R1–R3.
- Files are `tests/unit/test_translation_coverage_conditional_graph.py` and `ontokit/services/translation_coverage.py`.
- Write service tests first with mocked persistence, fake branch contents, and a deterministic executor substitute. Prove that provisional-only coverage counts and missing literals are correct with zero graph reads.
- Exercise both bulk paths with a mixed record set and branch annotations whose digests match or mismatch their records. Confirm that each call submits one parse and that the digest changes classification.
- Exercise a direct read with a configured ontology path and distinct branch contents. Assert that the read reflects the requested branch and coverage queries are absent.
- Run the focused tests against the existing service before adding the gate.

## Verification Contract

Run the requested service-only test selection with the installed interpreter.

```bash
scout_pytest "$SCOUT_REPOS/ontokit-api/.venv/bin/python" --noconftest \
  tests/unit/test_translation_coverage_conditional_graph.py \
  tests/unit/test_translation_ontology_path.py -k 'conditional_graph or rdf_format'
```

Run `pytest tests/ -v --cov=ontokit` before committing and compare each failure with base `551ab8f6`. Record the exact invocations and outcomes in the worker report.

## Definition of Done

The focused tests show zero graph reads without verified records, digest-dependent results with verified records, and direct branch reads without coverage queries. Record full-suite results and base comparisons, commit the plan and implementation by explicit path, and leave the worker report untracked.
