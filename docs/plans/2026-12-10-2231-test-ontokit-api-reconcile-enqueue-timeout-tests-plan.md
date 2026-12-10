---
title: Make change-history enqueue timeout tests deterministic
type: test
date: 2026-12-10
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Make change-history enqueue timeout tests deterministic

## Goal Capsule

Give maintainers reliable evidence that a stalled or failed history enqueue lets landing continue. Exercise the queue boundary with a test-controlled deadline (KTD1). Deliver one local commit for orchestrator review under the worker contract.

## Product Contract

### Summary

Retain the existing timeout case and cover both exception paths in the same unit test module.

### Problem Frame

The 10 ms deadline starts before the branch-head thread dispatch and can expire before the Redis call runs. The test still requires an awaited enqueue, so scheduling can make it fail. The flake is recorded in `docs/handoffs/2026-11-21-changes-feed-second-pass.md` and is still present at `origin/dev` (`8e79277b`).

### Requirements

- R1. Prove enqueue starts before the test triggers the service deadline. The service returns `None` and logs a warning classified as `TimeoutError`.
- R2. If branch-head lookup raises, the service returns `None`, skips enqueue and logs a warning with the lookup exception class.
- R3. If enqueue raises, the service returns `None` and logs a warning with the enqueue exception class.

## Planning Contract

### Key Technical Decisions

- KTD1. Stub thread dispatch and supply a Redis pool fake. Give the service a real asyncio timeout with no initial deadline. Arm it from inside the stalled queue fake and use a short outer timeout as a deadlock guard.
- KTD2. Use distinct exception classes and check the warning level, project, branch and exception class. Check whether enqueue was awaited and verify the job ID includes the returned head when it was.

## Implementation Units

### U1. Cover the three enqueue failure paths

Update `tests/unit/test_change_history_reconciler.py` first. All three cases must match the `history_enqueue` selector and exercise `enqueue_change_history` in `ontokit/services/change_history_reconciler.py`. Cover a stalled enqueue, a failed branch-head dispatch and a failed Redis enqueue per R1–R3. Use the existing `AsyncMock` and `caplog` conventions. Verify the focused selection and run the documented full suite before the commit.

## Verification Contract

Run the `history_enqueue` selection and the full pytest suite with coverage using the main checkout's installed interpreter, with this worktree on `PYTHONPATH`. Compare full-suite failures against the scouted base and record results in the untracked worker report.

## Definition of Done

All three targeted cases pass, the full-suite results and any base failures are recorded, and the plan and tests are staged by explicit path for one local commit. Remove temporary test artifacts from the worktree.
