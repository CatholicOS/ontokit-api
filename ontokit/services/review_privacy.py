"""Hide reviewer and author identity from readers who are not project members.

Owner decision, 2026-12-04: signed-out readers of a public project must not see
reviewer comments or user IDs and names. They still see the changes and whether
each was accepted or rejected.

Every redaction runs here, on the response models built for one caller, after
any cache lookup. Caches hold the unredacted rows; nothing in this module
mutates its input, so a redacted copy never flows back into a cache.

Audience rule: identity is visible to a signed-in project member (viewer or
above) and to a superadmin. A signed-in caller who holds no membership, such as
a stranger reading a public project, is treated like a signed-out caller: the
project's role model gives that caller no viewer standing.
"""

from __future__ import annotations

from ontokit.core.auth import CurrentUser
from ontokit.schemas.analytics import ChangeEvent, ProjectChangeItem, ProjectChangesResponse
from ontokit.schemas.compare import CompareItem, StoredDecision
from ontokit.schemas.project import ProjectResponse


def can_see_reviewer_identity(project: ProjectResponse, user: CurrentUser | None) -> bool:
    """Return whether this caller may read reviewer comments and author identity."""
    # AUTH_MODE=disabled hands browse-only callers a CurrentUser-shaped identity.
    if user is None or user.is_anonymous:
        return False
    return project.user_role is not None or user.is_superadmin


def redact_compare_item(item: CompareItem) -> CompareItem:
    """Return the item with its decision mark stripped of comment and reviewer ID."""
    if item.decision is None:
        return item
    mark = item.decision.model_copy(update={"comment": None, "user_id": None})
    return item.model_copy(update={"decision": mark})


def redact_stored_decision(mark: StoredDecision) -> StoredDecision:
    return mark.model_copy(update={"comment": None, "user_id": None})


def _redact_event(event: ChangeEvent) -> ChangeEvent:
    return event.model_copy(update={"user_id": None, "user_name": None})


def _redact_change_item(item: ProjectChangeItem) -> ProjectChangeItem:
    return item.model_copy(
        update={"authors": [], "events": [_redact_event(event) for event in item.events]}
    )


def redact_changes(response: ProjectChangesResponse) -> ProjectChangesResponse:
    """Drop author lists and event authorship from an analytics change feed.

    The author lists become empty rather than null entries: a list of nameless
    authors with counts would still show how many people worked on a change.
    """
    summary = response.summary.model_copy(update={"authors": []})
    return response.model_copy(
        update={
            "summary": summary,
            "items": [_redact_change_item(item) for item in response.items],
        }
    )
