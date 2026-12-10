---
title: Verify branch lock order and release - Plan
type: test
date: 2026-12-10
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Verify branch lock order and release - Plan

## Goal Capsule

Give maintainers an offline regression check for deadlock-safe branch lock acquisition and recovery after a failed acquisition. Deliver one local commit with the plan and contract tests for orchestrator review.

## Product Contract

### Problem Frame

`ontokit/services/branch_lock.py` acquires local asyncio locks and transaction-scoped PostgreSQL advisory locks. At `origin/dev` (`e10c773b`), the PostgreSQL suite in `tests/integration/test_pull_request_concurrency.py` covers concurrent PR operations. The unit suite has no direct checks for advisory key order or local cleanup when acquisition fails midway.

### Requirements

- R1. Verify one branch writer excludes a competing writer on the same project and branch until the holder exits.
- R2. Verify branch sets acquire keys in sorted branch order, with the project allocation key first for PR writes.
- R3. Verify a failed second branch acquisition propagates its error and lets waiting writers acquire both branch locks and the project allocation lock.

### Scope Boundaries

Production lock code and the PostgreSQL integration suite stay outside this test change.

## Planning Contract

### Key Technical Decisions

- KTD1. Record the bound advisory key in a fake async session. Supply a set with controlled reverse iteration so a regression to iteration order fails under any hash seed.
- KTD2. Pause the failing advisory call with an event while competing callers start. Prefailure waiters keep references to the weakly held local locks, so successful re-entry proves release of the actual locks. Put an outer timeout around each concurrent test to bound deadlock failures.

## Implementation Units

### U1. Add offline branch lock contract tests

Cover R1–R3 in `tests/unit/test_branch_lock.py` through the three public context managers. Write the characterization tests first. Use the existing explicit pytest asyncio marker convention.

- Hold a single branch. Start a same-branch writer, verify it is blocked, then verify it enters after the holder exits.
- Pass a reverse-iterating two-branch set through each multi-lock entry point. Check the complete key sequence on entry to the protected section.
- Fail the second branch advisory call in a PR acquisition. For separate runs, start a contender on the first branch, the failing branch, or a PR with the same project and a disjoint branch. Verify it waits, then enters after the original error propagates.

## Verification Contract

Use the main checkout's installed interpreter read-only, with the current worktree on `PYTHONPATH`.
Run the focused tests with `-m pytest -q -p no:cacheprovider -o addopts= --noconftest tests/unit/test_branch_lock.py`.
Run the documented full suite with `-m pytest tests/ -v --cov=ontokit` before committing. Compare any failures against the base under the same offline conditions.

## Definition of Done

The focused suite passes and the full-suite results include any reproduced base failures. Stage only the plan and tests for the local commit. Record the commit, test evidence and pending host checks in the untracked worker report.
