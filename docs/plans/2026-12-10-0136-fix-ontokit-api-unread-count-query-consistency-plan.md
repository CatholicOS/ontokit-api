---
title: Consistent notification counts - Plan
type: fix
date: 2026-12-10
product_contract_source: ce-plan-bootstrap
---

# Consistent notification counts - Plan

## Goal Capsule

Users see consistent notification totals for their selected filter and a stable set of results when notifications share a timestamp. The worker task governs scope and local delivery. The worker leaves verified local commits for the orchestrator.

## Product Contract

### Problem Frame

On `origin/dev` at `147e2df4`, `NotificationService.list_notifications` reads the two counts in separate statements. An unread-only list repeats the same aggregate, and the timestamp sort leaves tied rows at the 100-item cutoff unordered.

### Requirements

- R1. For unread-only requests, return unread items and reuse one user-scoped unread count as both `total` and `unread_count`.
- R2. For mixed requests, return read and unread items, and get the user's full total and unread subset in one count statement.
- R3. Return at most 100 items, newest first, with a stable order for tied timestamps. Both counts cover the matching rows beyond the item cap.
- R4. Return zero counts and an empty list when the filter matches no rows.

## Planning Contract

- KTD1. Keep the item query separate. For mixed requests use `COUNT(*)` and a count filtered on `is_read IS false` in one user-scoped aggregate. This gives the two counts the same statement snapshot. Unread-only requests can reuse the unread predicate in a single scalar count.
- KTD2. Sort by `created_at DESC, id DESC`. The primary key makes the ordering unique without changing the primary timestamp sort.

## Implementation Units

### U1. Cover count and ordering behavior

Extend `tests/unit/test_notification_service.py` with the existing async session and result doubles before editing the service. Cover the mixed and unread-only queries, zero results in both modes, and equal timestamps at the cap. Check that the count query is uncapped and user-scoped and that listing takes two database calls. Use distinct mixed totals and synthetic rows.

Update the mixed-list session double in `tests/unit/test_pr_party_notifications.py` so its nullable-project serialization test exercises the combined aggregate.

### U2. Read consistent counts and stabilize the list

Update `ontokit/services/notification_service.py` to satisfy R1–R4 using the existing response schema and SQLAlchemy query patterns. This follows the regression tests in U1.

## Verification Contract

Run `scout_pytest "$SCOUT_REPOS/ontokit-api/.venv/bin/python" --noconftest tests/unit/test_notification_service.py` or its direct pytest equivalent if the scout helper is unavailable. Before each commit, run `pytest tests/ -v --cov=ontokit` with the main checkout's interpreter and this worktree on `PYTHONPATH`. Compare failures with the task base and record the counts and exit statuses.

## Definition of Done

The targeted tests pass, the documented suite has been exercised within the offline environment, and the local commits and worker report give the orchestrator the verification results.
