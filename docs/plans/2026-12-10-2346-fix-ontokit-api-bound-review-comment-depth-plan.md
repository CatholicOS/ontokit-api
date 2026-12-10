---
title: Bound pull-request comment nesting
type: fix
date: 2026-12-10
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Bound pull-request comment nesting

## Goal Capsule

The [December 5 drain handoff](../handoffs/2026-12-05-drain-status.md) records that deep comment threads can cause the API to return a server error. Bound reply depth on writes and reads, and keep legacy replies visible. Deliver local commits and hand verification evidence to the orchestrator.

## Product Contract

- R1. Accept replies through depth 10, counting a top-level comment as depth 0. Return HTTP 422 for deeper replies before persistence, suggestion updates, or mirroring. Preserve HTTP 404 for a missing parent or a parent on another pull request.
- R2. Keep each listed subthread within the same limit. Return overflow as additional items with their original parent IDs. Preserve ordinary thread shape and count the entries in `items` in `total`.
- R3. Preserve comment text for public readers and redact every author's identity, including in overflow subthreads.

## Planning Contract

- KTD1. Define the depth limit with the comment schemas so response and request documentation use the same value as the service. Follow at most that many parent links within the pull request before creating a reply.
- KTD2. Fetch a flat list scoped to the pull request and assemble the response iteratively from parent IDs. Preserve chronological order within sibling lists and among returned subthread roots. Cap the edit response at the same depth because it also returns a comment tree.

## Implementation Units

### U1. Specify the regression

Add `tests/unit/test_comment_thread_depth.py` before changing production code. Use fake persistence and a fake mirror. Exercise create at the boundary, rejected deeper creates, and their lack of side effects. Use the FastAPI GET route to serialize ordinary and very deep legacy threads, asserting bounded nesting, original parent IDs, and reader redaction throughout.

### U2. Implement bounded comment handling

Update `ontokit/services/pull_request_service.py`, `ontokit/schemas/pull_request.py`, and `ontokit/api/routes/pull_requests.py`. Cover R1–R3 through the existing routes and response models. Run the new and adjacent tests to confirm the regression is fixed.

## Verification Contract

Use the main checkout's interpreter with this worktree on `PYTHONPATH`. Run the task's acceptance selection and the documented full suite before each commit. Compare failures against `2737bb0e4` under the same offline conditions and record the commands, counts, and exit statuses.

## Definition of Done

The branch contains the plan and verified implementation in focused local commits. The untracked worker report records the evidence and any remaining host checks.
