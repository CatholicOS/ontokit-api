---
title: Release storage responses after download cancellation - Plan
type: fix
date: 2026-12-10
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Release storage responses after download cancellation - Plan

## Goal Capsule

A cancelled download must leave the MinIO response slot available for another request. Keep the response lifecycle in one synchronous worker (KTD1) and deliver the plan and fix together in one local commit for the orchestrator. The worker task and repository instructions govern delivery. Stop if this behavior is already implemented on `origin/dev`.

## Product Contract

On `origin/dev` at `551ab8f6`, `ontokit/services/storage.py` awaits acquisition before dispatching cleanup. If the await is cancelled after MinIO acquires the response, cleanup never runs. An exception from `close()` also skips `release_conn()`.

### Requirements

- R1. Each acquired response is read and cleaned up by one worker, even if the caller cancels at the await boundary.
- R2. Attempt `close()` and then `release_conn()` exactly once per acquired response, including when reading or closing raises.
- R3. Downloads return bytes on success. Cancellation propagates to the caller. An `S3Error` still becomes a chained `StorageError` with the existing message prefix. Other exceptions still propagate.

## Planning Contract

- KTD1. Dispatch acquisition, reading, and cleanup in one `asyncio.to_thread` call. The worker owns the response as soon as MinIO returns it, so cancellation can discard the worker's result safely.
- KTD2. Nest cleanup so the release attempt follows the close attempt even when either reading or closing raises. Preserve the existing `S3Error` handler around the await.

## Implementation Units

### U1. Keep the response lifecycle in one worker

Exercise R1–R3 through `StorageService.download_file`. Add the regression cases in `tests/unit/test_storage_download_lifecycle.py` before editing `ontokit/services/storage.py`. Follow the mocked MinIO setup in `tests/unit/test_storage.py`.

- Hold the executor result after acquisition, cancel the awaiting caller and verify it receives `CancelledError`. Assert cleanup order and exact calls for the acquired response, then download a second object through the same simulated response slot and verify its bytes and cleanup.
- Inject failures from `read()` and `close()`. Verify release is attempted exactly once and that S3 and other errors follow R3.

## Verification Contract

Use the installed interpreter with this worktree on `PYTHONPATH`. Run the standalone lifecycle tests with `pytest --noconftest tests/unit/test_storage_download_lifecycle.py` and the documented full suite with `pytest tests/ -v --cov=ontokit` before committing. Compare full-suite failures against the scouted base. Use in-memory doubles for lifecycle tests and the repository's offline test conditions.

## Definition of Done

The regression tests reproduce the cancellation leak and skipped release on the base and pass with the fix. Record full-suite counts, any base failures, and the local commit in the untracked worker report.
