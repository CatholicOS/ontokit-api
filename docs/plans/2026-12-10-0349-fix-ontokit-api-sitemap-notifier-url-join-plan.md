---
title: Handle trailing slashes in the sitemap notifier - Plan
type: fix
date: 2026-12-10
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Handle trailing slashes in the sitemap notifier - Plan

## Goal Capsule

Public project changes reach the frontend sitemap endpoint with either spelling of the configured frontend base URL.

## Product Contract

### Problem Frame

At `origin/dev` (`d7054b08`), the sitemap notifier appends `/api/sitemap` to the configured frontend base verbatim. A trailing slash produces a double slash in the request path. Project routes schedule these notifications as background tasks.

### Requirements

- R1. Sitemap add and remove send exactly the same endpoint URL for frontend bases with and without a trailing slash.
- R2. An HTTP error response or an HTTPX transport exception is logged and finishes without raising to the caller.

## Planning Contract

- KTD1. Strip trailing slashes from the base in `_post`, the one URL construction point shared by add and remove. Preserve any path prefix and the existing request and error handling. Covers R1–R2.

## Implementation Units

### U1. Cover and fix the shared URL construction

Cover R1–R2 in `tests/unit/test_sitemap_notifier.py` and `ontokit/services/sitemap_notifier.py`.

1. Parameterize the add and remove tests with both base spellings. Assert the exact URL and JSON using a fake HTTP client and synthetic settings. Retain coverage of the unconfigured and optional timestamp cases.
2. Add a mocked HTTP error response and a mocked transport exception through the public notifier functions. Assert the warning and normal return for each. Run the focused tests before the fix and verify that the trailing-slash cases expose the extra slash.
3. Apply KTD1 and rerun the focused tests.

## Verification Contract

Use the main checkout's installed interpreter in read-only mode with this worktree on `PYTHONPATH`. Run `-m pytest --noconftest -o addopts= -q tests/unit/test_sitemap_notifier.py` and the documented full suite with `-m pytest tests/ -v --cov=ontokit` under the repository memory cap. Compare full-suite failures against the base under the same offline conditions.

## Definition of Done

The focused suite passes, full-suite results account for any base failures, and only the plan, notifier, and targeted tests are committed. Record the local commit and host follow-up in the untracked worker report.
