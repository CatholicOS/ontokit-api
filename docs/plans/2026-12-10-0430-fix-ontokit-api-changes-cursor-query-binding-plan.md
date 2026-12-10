---
title: Bind changes-feed cursors to their issuing query
type: fix
date: 2026-12-10
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Bind changes-feed cursors to their issuing query

## Goal Capsule

Readers can continue a changes-feed snapshot and get a clear error if they reuse a new cursor with a different query. Use the worker brief for scope and repository instructions for local verification. Deliver local commits and a worker report to the orchestrator, who owns publication.

## Product Contract

### Summary

Issue compact cursors that bind the feed query while accepting existing in-flight cursors.

### Problem Frame

`ChangeEventService.list_changes` on `origin/dev` at `8e79277b` applies a decoded page position to the receiving query. The cursor carries the window end and snapshot, so a changed project, branch, window length, or filter can silently skip results.

### Requirements

- R1. Reject reuse of a newly issued cursor across a different project, resolved branch, time window, or origin, author, entity type, or event type filter through `InvalidChangesCursor`.
- R2. Treat a filter's order and duplicates as immaterial, matching SQL membership. Keep the cursor compatible with a different page size.
- R3. Accept current-format cursors and bind any continuation they issue. Preserve the snapshot and window across pages and keep the 4096-character HTTP guard.

## Planning Contract

### Key Technical Decisions

- KTD1. Hash canonical structured query inputs, including the stored window end and requested days. Sort and deduplicate each filter independently and treat an empty filter as omitted. Store a fixed-size fingerprint so filter lengths cannot inflate the cursor.
- KTD2. Use an explicit prefix for the new format. A legacy cursor begins with an ISO timestamp, so the decoder can distinguish formats while allowing delimiters in the trailing IRI. Store the new timestamps in basic ISO format with implicit UTC. The 20 bytes saved across both timestamps cover the version marker, 96-bit fingerprint, and their separators, keeping the encoded size at or below the legacy size for the same position. Keep the existing snapshot, timestamp, and IRI validation for both formats.

## Implementation Units

### U1. Prove cursor behavior in the SQLite suite

Cover R1–R3 in `tests/unit/test_project_changes_cursor.py`. Run the new cases against the base service before editing it. The SQLite seam exercises the real feed queries and cursor codec with deterministic event visibility.

- Seed two projects and two branches. Issue a cursor and change the project, branch, days, and each filter independently. Expect `InvalidChangesCursor` on each continuation.
- Traverse a filtered snapshot with reordered and repeated filter values. Insert events recorded outside the pinned snapshot between pages and verify item order, window, summary, and termination.
- Resume a literal legacy cursor and verify its newly issued continuation is bound to the query that used it. Exercise malformed data and preserve IRI delimiter handling.
- Issue a continuation for a multibyte IRI whose legacy encoding reached the HTTP limit. Verify the new token fits and resumes correctly.

### U2. Bind the service cursor

Depends on U1. Implement KTD1 and KTD2 in `ontokit/services/change_event_service.py` and verify R1–R3 through the suite. Check the binding before executing the continuation queries. Reuse the analytics route's existing error mapping and length limit.

## Verification Contract

Use the installed main API interpreter with this worktree on `PYTHONPATH`. Run the cursor and feed suites, then the documented full pytest suite with coverage and the repository memory cap before each commit. Compare full-suite failures to the branch base under the same environment.

## Definition of Done

The SQLite suites verify query mismatch rejection, equivalent filter acceptance, pinned pagination, and legacy continuation. Keep the plan and the behavior change in focused local commits. Record test counts, exit codes, baseline failures, and the orchestrator handoff in the untracked worker report.
