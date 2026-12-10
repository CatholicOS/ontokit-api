"""Hide people's identity from readers who are not project members.

Owner decisions:

- 2026-12-04: signed-out readers of a public project must not see reviewer
  comments or user IDs and names. They still see the changes and whether each
  was accepted or rejected.
- 2026-12-05: "Hide author names and emails from signed-out readers on the
  older public-project pages (pull requests, revision history, branches,
  activity, contributors)", emails first.

Every redaction runs here, on the response models built for one caller, after
any cache lookup. Caches hold the unredacted rows; nothing in this module
mutates its input (each function returns a ``model_copy``), so a redacted copy
never flows back into a cache and a full copy never reaches a redacted reader.

Audience rule: identity is visible to a signed-in project member (viewer or
above) and to a superadmin. A signed-in caller who holds no membership, such as
a stranger reading a public project, is treated like a signed-out caller: the
project's role model gives that caller no viewer standing. Private projects
already refuse non-members, so only public projects ever reach the redacted
branch.

For a redacted reader:

- emails, names, and user IDs read null (field names stay present);
- lists of people (``top_editors``, contributors, ``authors``, members) read
  ``[]``; counts that identify nobody stay;
- commit messages lose person trailer lines (``Co-authored-by``,
  ``Signed-off-by``, ``Reviewed-by`` and the like, with or without an email
  address) and email-bearing trailers in the final footer. Other email
  addresses in a commit message read ``[email hidden]``. Pull request titles,
  descriptions, and review and comment bodies are the project's work product
  and stay verbatim.
"""

from __future__ import annotations

import re
from typing import Annotated, TypeVar
from uuid import UUID

from fastapi import Depends, Response
from pydantic import BaseModel
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.core.auth import CurrentUser, OptionalUser
from ontokit.core.database import get_db
from ontokit.models.project import ProjectMember
from ontokit.schemas.analytics import (
    ChangeEvent,
    ContributorStats,
    EntityHistoryResponse,
    ProjectActivity,
    ProjectChangeItem,
    ProjectChangesResponse,
)
from ontokit.schemas.compare import CompareItem, StoredDecision
from ontokit.schemas.project import (
    BranchInfo,
    BranchListResponse,
    MemberListResponse,
    ProjectListResponse,
    ProjectResponse,
    RevisionCommit,
    RevisionHistoryResponse,
)
from ontokit.schemas.pull_request import (
    CommentListResponse,
    CommentResponse,
    PRCommit,
    PRCommitListResponse,
    PRListResponse,
    PRResponse,
    ReviewListResponse,
    ReviewResponse,
)

EMAIL_PLACEHOLDER = "[email hidden]"

_Run = TypeVar("_Run", bound=BaseModel)

# Keep commas inside quoted directive values, such as no-cache="X-Name, X-ID".
_CACHE_DIRECTIVE = re.compile(r'(?:[^",]|"(?:[^"\\]|\\.)*")+')

_EMAIL = re.compile(
    # A dotted domain, or any address inside angle brackets ("<root@buildhost>").
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|<[^<>@\s]+@[^<>@\s]+>"
)
# A git trailer: "Token: value", where the token holds no spaces.
_TRAILER = re.compile(r"^\s*[A-Za-z][A-Za-z0-9-]*\s*:\s")
# Trailers that name a person; they go even when they carry no email address.
_PERSON_TRAILER = re.compile(
    r"^\s*(?:co-authored|signed-off|reviewed|acked|tested|reported|suggested|helped|"
    r"approved|reported-and-tested)-by\s*:|^\s*cc\s*:",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Audience
# ---------------------------------------------------------------------------


def _is_signed_out(user: CurrentUser | None) -> bool:
    # AUTH_MODE=disabled hands browse-only callers a CurrentUser-shaped identity.
    return user is None or user.is_anonymous


def can_see_identity(project: ProjectResponse, user: CurrentUser | None) -> bool:
    """Return whether this caller may read people's identity on this project."""
    if user is None or _is_signed_out(user):
        return False
    return project.user_role is not None or user.is_superadmin


async def caller_sees_identity(
    db: AsyncSession, project_id: UUID, user: CurrentUser | None
) -> bool:
    """Membership check for routes that never build a ``ProjectResponse``."""
    if user is None or _is_signed_out(user):
        return False
    if user.is_superadmin:
        return True
    found = await db.scalar(
        select(
            exists().where(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user.id,
            )
        )
    )
    return bool(found)


async def _sees_identity_dependency(
    project_id: UUID,
    user: OptionalUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    response: Response,
) -> bool:
    headers = response.headers
    cache_control = ", ".join(headers.getlist("Cache-Control"))
    directives = [
        directive
        for value in _CACHE_DIRECTIVE.findall(cache_control)
        if (directive := value.strip())
        and directive.partition("=")[0].strip().lower() not in {"private", "public", "s-maxage"}
    ]
    headers["Cache-Control"] = ", ".join(["private", *directives])

    vary = ", ".join(headers.getlist("Vary"))
    vary_fields = {field.strip().lower() for field in vary.split(",")}
    if vary_fields.isdisjoint({"*", "authorization"}):
        headers["Vary"] = f"{vary}, Authorization" if vary else "Authorization"

    return await caller_sees_identity(db, project_id, user)


SeesIdentity = Annotated[bool, Depends(_sees_identity_dependency)]
"""Route dependency: whether the caller may read identity on ``{project_id}``."""


# ---------------------------------------------------------------------------
# Free text
# ---------------------------------------------------------------------------


def _commit_trailer_block(lines: list[str]) -> range:
    """Find a final paragraph of trailer lines separated from the message by a blank line."""
    end = len(lines)
    while end and not lines[end - 1].strip():
        end -= 1

    for index in range(end - 1, -1, -1):
        line = lines[index]
        if not line.strip():
            if any(previous.strip() for previous in lines[:index]):
                return range(index + 1, end)
            break
        if not (_TRAILER.match(line) or _PERSON_TRAILER.match(line)):
            break
    return range(0)


def redact_commit_message(message: str) -> str:
    """Remove person lines and email-bearing footer trailers, then mask remaining addresses."""
    lines = message.split("\n")
    trailer_block = _commit_trailer_block(lines)
    kept = [
        line
        for index, line in enumerate(lines)
        if not (_PERSON_TRAILER.match(line) or (index in trailer_block and _EMAIL.search(line)))
    ]
    text = "\n".join(kept)
    if len(kept) != len(lines):
        text = text.rstrip()
    return _EMAIL.sub(EMAIL_PLACEHOLDER, text)


# ---------------------------------------------------------------------------
# Compare and change feed (2026-12-04)
# ---------------------------------------------------------------------------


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
    Events keep ``commit_hash``: every route that maps a hash to its author
    (revisions, pull request commits) is redacted for the same readers.
    """
    summary = response.summary.model_copy(update={"authors": []})
    return response.model_copy(
        update={
            "summary": summary,
            "items": [_redact_change_item(item) for item in response.items],
        }
    )


# ---------------------------------------------------------------------------
# Analytics (2026-12-05)
# ---------------------------------------------------------------------------


def redact_entity_history(response: EntityHistoryResponse) -> EntityHistoryResponse:
    return response.model_copy(
        update={"events": [_redact_event(event) for event in response.events]}
    )


def redact_activity(response: ProjectActivity) -> ProjectActivity:
    """Keep daily and total counts; drop the named editor ranking."""
    return response.model_copy(update={"top_editors": []})


def redact_contributors(_contributors: list[ContributorStats]) -> list[ContributorStats]:
    """A contributor list is a list of people; a redacted reader gets none."""
    return []


# ---------------------------------------------------------------------------
# Projects, members, revisions, branches (2026-12-05)
# ---------------------------------------------------------------------------


def redact_project(project: ProjectResponse) -> ProjectResponse:
    return project.model_copy(update={"owner_id": None, "owner": None})


def redact_project_list(
    response: ProjectListResponse, user: CurrentUser | None
) -> ProjectListResponse:
    """Redact each project the caller holds no membership in."""
    return response.model_copy(
        update={
            "items": [
                item if can_see_identity(item, user) else redact_project(item)
                for item in response.items
            ]
        }
    )


def redact_triggered_by(run: _Run) -> _Run:
    """Null the user ID that started a normalization run."""
    return run.model_copy(update={"triggered_by": None})


def redact_members(response: MemberListResponse) -> MemberListResponse:
    """A signed-in non-member keeps the member count and sees no one."""
    return response.model_copy(update={"items": []})


def _redact_revision(commit: RevisionCommit) -> RevisionCommit:
    return commit.model_copy(
        update={
            "author_name": None,
            "author_email": None,
            "message": redact_commit_message(commit.message),
        }
    )


def redact_revisions(response: RevisionHistoryResponse) -> RevisionHistoryResponse:
    return response.model_copy(
        update={"commits": [_redact_revision(commit) for commit in response.commits]}
    )


def _redact_branch(branch: BranchInfo) -> BranchInfo:
    message = branch.commit_message
    return branch.model_copy(
        update={
            "created_by_id": None,
            "created_by_name": None,
            "commit_message": redact_commit_message(message) if message is not None else None,
        }
    )


def redact_branches(response: BranchListResponse) -> BranchListResponse:
    return response.model_copy(
        update={"items": [_redact_branch(branch) for branch in response.items]}
    )


# ---------------------------------------------------------------------------
# Pull requests (2026-12-05)
# ---------------------------------------------------------------------------


def redact_pull_request(pr: PRResponse) -> PRResponse:
    return pr.model_copy(
        update={"author_id": None, "author": None, "merged_by": None, "merged_by_user": None}
    )


def redact_pull_request_list(response: PRListResponse) -> PRListResponse:
    return response.model_copy(update={"items": [redact_pull_request(pr) for pr in response.items]})


def _redact_review(review: ReviewResponse) -> ReviewResponse:
    return review.model_copy(update={"reviewer_id": None, "reviewer": None})


def redact_reviews(response: ReviewListResponse) -> ReviewListResponse:
    return response.model_copy(
        update={"items": [_redact_review(review) for review in response.items]}
    )


def _redact_comment(comment: CommentResponse) -> CommentResponse:
    return comment.model_copy(
        update={
            "author_id": None,
            "author": None,
            "replies": [_redact_comment(reply) for reply in comment.replies],
        }
    )


def redact_comments(response: CommentListResponse) -> CommentListResponse:
    return response.model_copy(
        update={"items": [_redact_comment(comment) for comment in response.items]}
    )


def _redact_pr_commit(commit: PRCommit) -> PRCommit:
    return commit.model_copy(
        update={
            "author_name": None,
            "author_email": None,
            "message": redact_commit_message(commit.message),
        }
    )


def redact_pr_commits(response: PRCommitListResponse) -> PRCommitListResponse:
    return response.model_copy(
        update={"items": [_redact_pr_commit(commit) for commit in response.items]}
    )
