---
title: Preserve commit message prose during email redaction
type: fix
date: 2026-12-10
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Preserve commit message prose during email redaction

## Goal Capsule

Readers who receive redacted commit messages can still read contact notes and other prose. Deliver one local change for the orchestrator under the worker contract.

## Product Contract

### Summary

Mask email addresses in prose and remove email-bearing Git footer metadata.

### Problem Frame

At the checked `origin/dev` tip (`2737bb0e`), the shared redactor treats a token followed by a colon and space as a trailer anywhere in a commit message. A contact note can disappear from the subject or body. See [December 5 drain handoff](../handoffs/2026-12-05-drain-status.md).

### Requirements

- R1. Preserve ordinary subject and body lines, replacing detected addresses with the existing placeholder.
- R2. Drop generic email-bearing lines only in the final Git trailer block and retain other footer metadata.
- R3. Keep the existing suppression of person trailer lines and masking of bracketed host-only addresses. Support CRLF input and preserve retained line endings.

## Planning Contract

### Key Technical Decisions

- KTD1. Inspect the original message for a final, blank-separated paragraph of trailer lines after the subject. Require the whole paragraph to look like trailers so that mixed prose keeps its text. This applies the conventional footer shape described in the [Git trailer documentation](https://git-scm.com/docs/git-interpret-trailers).
- KTD2. Keep person-line suppression and address substitution independent of the footer boundary. All retained text still goes through the shared email mask.

## Implementation Units

### U1. Limit generic trailer removal to the footer

- **Requirements** R1–R3
- **Dependencies** Existing API dependencies in the main checkout's read-only environment.
- **Files** `ontokit/services/reader_privacy.py` and `tests/unit/test_reader_privacy_routes.py`.
- **Execution** Add synthetic regression cases and prove they fail before changing the shared redactor. Use the existing parametrized redaction tests, which exercise the same function used by revision, branch and pull request reads.
- **Test scenarios**
  - Preserve a single-line contact subject with a masked address.
  - Preserve colon-bearing notes beside prose in the first or final paragraph, and in a body paragraph followed by a separate footer.
  - Drop email-bearing and person trailers in a footer while preserving reference metadata. Suppress person lines in prose as before.
  - Preserve CRLF in retained text, including a bracketed host-only address masked in prose, and remove email-bearing metadata from a CRLF footer.

## Verification Contract

Run the `commit_message` selection and the documented full pytest suite with coverage from the assigned worktree using the installed API interpreter. Compare any unrelated failures against the base and record counts and exit codes.

## Definition of Done

The focused cases pass, full-suite evidence is recorded, and the plan, tests and fix are committed locally. The untracked worker report gives the orchestrator the commit and any remaining gates.
