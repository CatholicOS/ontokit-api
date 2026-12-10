---
title: Review identity cache headers - Plan
type: fix
date: 2026-12-10
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Review identity cache headers - Plan

## Goal Capsule

- **Objective** Keep GET responses that carry viewer-dependent review identity out of shared caches.
- **Means** Set the headers through `SeesIdentity` (KTD1).
- **Delivery** Follow the task and repository instructions in the assigned worktree. The worker writes local commits and a verification receipt. The orchestrator owns publication and any host-only checks.
- **Stop condition** If the live `dev` branch already has the fix or work control requests a stop, return the observed evidence.

## Product Contract

### Summary

Apply a private cache policy to the GET routes that use the shared identity dependency.

### Problem Frame

Pull request reads use project membership to decide whether to include people's identity. The December 5 drain handoff records that those responses lack cache headers for viewer-dependent content. See [drain status](../handoffs/2026-12-05-drain-status.md#next-steps).

### Requirements

- R1. Return an unrestricted `private` cache directive and vary by `Authorization` for member and public-reader responses within the shared dependency's scope.
- R2. Preserve compatible cache directives, other `Vary` fields, status codes, and response bodies.
- R3. Preserve the cache behavior of routes outside the dependency.

## Planning Contract

### Key Technical Decisions

- KTD1. **Use the injected FastAPI response in `SeesIdentity`.** Build on `ontokit/services/reader_privacy.py` so the same policy applies for either result of the membership check. The pull-request list, detail, reviews, comments, and commits routes and the project members route use this dependency.
- KTD2. **Merge the existing header values.** Keep compatible directives such as `max-age`, `no-store`, and quoted field lists. Replace shared-cache directives and field-qualified `private` with the unrestricted directive. Match `Vary` fields case-insensitively and preserve a wildcard as the complete value.

## Implementation Units

### U1. Protect review GET responses

- **Files** `ontokit/services/reader_privacy.py` and `tests/unit/test_review_identity_cache_headers.py`.
- **Execution note** Write the HTTP regression first and observe the missing headers before changing the dependency.
- **Approach** Mount the pull-request router in a small FastAPI app and use HTTPX ASGI transport. Override auth and database dependencies asynchronously with synthetic identities and a mocked membership lookup. Add isolated routes for header composition and the control case.
- **Test scenarios** Assert the member sees the author and a public reader receives redacted identity with the same private cache policy and successful response status. Verify existing directives and `Vary` fields survive composition, and check the cache headers of a route outside the dependency.

## Verification Contract

Use the main checkout's interpreter with this worktree on `PYTHONPATH`. Run the focused regression before and after implementation. Run the documented `pytest tests/ -v --cov=ontokit` gate before each commit, with bounded offline retries where necessary. Compare any failures with `52be7828` and record counts and exit statuses.

## Definition of Done

R1–R3 have passing in-process coverage. The branch carries focused local commits, and the untracked worker report gives the orchestrator the test and base comparison evidence.
