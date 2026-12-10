"""Readers who are not project members never receive people's identity.

Owner decision, 2026-12-05: "Hide author names and emails from signed-out
readers on the older public-project pages (pull requests, revision history,
branches, activity, contributors)", emails first.

Each route runs for five callers: signed out, signed in without membership,
viewer, editor, and superadmin. The first two must receive no name, email, or
user ID anywhere in the body; the last three must receive all of them. Every
fixture plants the same identity tokens, so a missing redaction call shows up
as a token in a redacted body.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.api.routes import normalization as normalization_routes
from ontokit.api.routes import projects as project_routes
from ontokit.api.routes import pull_requests as pr_routes
from ontokit.api.routes.analytics import get_change_events
from ontokit.core.auth import (
    CurrentUser,
    get_current_user,
    get_current_user_optional,
    get_current_user_with_token,
)
from ontokit.core.database import get_db
from ontokit.main import app
from ontokit.schemas.analytics import (
    ActivityDay,
    ChangeEvent,
    ContributorStats,
    EntityHistoryResponse,
    ProjectActivity,
    TopEditor,
)
from ontokit.schemas.project import (
    MemberListResponse,
    MemberResponse,
    MemberUser,
    ProjectListResponse,
    ProjectOwner,
    ProjectResponse,
)
from ontokit.schemas.pull_request import (
    CommentListResponse,
    CommentResponse,
    PRCommit,
    PRCommitListResponse,
    PRListResponse,
    PRResponse,
    PRUser,
    ReviewListResponse,
    ReviewResponse,
)
from ontokit.services.reader_privacy import EMAIL_PLACEHOLDER, redact_commit_message

PROJECT_ID = "12345678-1234-5678-1234-567812345678"
PROJECT_UUID = UUID(PROJECT_ID)
BASE = f"/api/v1/projects/{PROJECT_ID}"
NOW = datetime(2026, 12, 5, tzinfo=UTC)

# Identity tokens planted in every fixture. None may reach a redacted reader.
AUTHOR_ID = "author-subject-7"
AUTHOR_NAME = "Ada Author"
AUTHOR_EMAIL = "ada.author@example.org"
CO_AUTHOR_EMAIL = "bob.coauthor@example.org"
IDENTITY = (AUTHOR_ID, AUTHOR_NAME, AUTHOR_EMAIL, CO_AUTHOR_EMAIL)
# Public work product. It must reach every reader.
TITLE = "Add contract classes"
BODY = "Please split the Contract class first."
COMMIT_MESSAGE = f"Add contract classes\n\nCo-authored-by: Bob <{CO_AUTHOR_EMAIL}>\n"

ANON = None
STRANGER = CurrentUser(id="stranger-1", name="Stranger", email="s@example.net", roles=[])
VIEWER = CurrentUser(id="viewer-1", name="Viewer", roles=[])
EDITOR = CurrentUser(id="editor-1", name="Editor", roles=[])
ROOT = CurrentUser(id="root-1", name="Root", roles=[])
ROLES: dict[str, str] = {VIEWER.id: "viewer", EDITOR.id: "editor"}

PERSONAS = [
    pytest.param(ANON, False, id="signed-out"),
    pytest.param(STRANGER, False, id="non-member"),
    pytest.param(VIEWER, True, id="viewer"),
    pytest.param(EDITOR, True, id="editor"),
    pytest.param(ROOT, True, id="superadmin"),
]
SIGNED_IN = PERSONAS[1:]


# ---- fixtures ---------------------------------------------------------------


def _project(user: CurrentUser | None) -> ProjectResponse:
    return ProjectResponse(
        id=PROJECT_UUID,
        name="Public ontology",
        is_public=True,
        owner_id=AUTHOR_ID,
        owner=ProjectOwner(id=AUTHOR_ID, name=AUTHOR_NAME, email=AUTHOR_EMAIL),
        created_at=NOW,
        user_role=ROLES.get(user.id) if user else None,  # type: ignore[arg-type]
        is_superadmin=user is ROOT,
    )


def _pr() -> PRResponse:
    author = PRUser(id=AUTHOR_ID, name=AUTHOR_NAME, email=AUTHOR_EMAIL)
    return PRResponse(
        id=PROJECT_UUID,
        project_id=PROJECT_UUID,
        pr_number=1,
        title=TITLE,
        description=BODY,
        source_branch="feature",
        target_branch="main",
        status="merged",
        author_id=AUTHOR_ID,
        author=author,
        merged_by=AUTHOR_ID,
        merged_by_user=PRUser(id=AUTHOR_ID),
        created_at=NOW,
    )


def _comment(replies: list[CommentResponse] | None = None) -> CommentResponse:
    return CommentResponse(
        id=PROJECT_UUID,
        pull_request_id=PROJECT_UUID,
        body=BODY,
        author_id=AUTHOR_ID,
        author=PRUser(id=AUTHOR_ID, name=AUTHOR_NAME, email=AUTHOR_EMAIL),
        created_at=NOW,
        replies=replies or [],
    )


def _event() -> ChangeEvent:
    return ChangeEvent(
        id="1",
        project_id=PROJECT_ID,
        branch="main",
        entity_iri="http://example.org/Contract",
        entity_type="class",
        event_type="update",
        user_id=AUTHOR_ID,
        user_name=AUTHOR_NAME,
        commit_hash="abc123",
        created_at=NOW.isoformat(),
    )


@pytest.fixture
def services() -> SimpleNamespace:
    project_service = MagicMock()
    project_service.get_branch_preference = AsyncMock(return_value=None)
    project_service.list_members = AsyncMock(
        return_value=MemberListResponse(
            items=[
                MemberResponse(
                    id=PROJECT_UUID,
                    project_id=PROJECT_UUID,
                    user_id=AUTHOR_ID,
                    role="owner",
                    user=MemberUser(id=AUTHOR_ID, name=AUTHOR_NAME, email=AUTHOR_EMAIL),
                    created_at=NOW,
                )
            ],
            total=1,
        )
    )

    pr_service = MagicMock()
    pr_service.list_pull_requests = AsyncMock(
        return_value=PRListResponse(items=[_pr()], total=1, skip=0, limit=20)
    )
    pr_service.get_pull_request = AsyncMock(return_value=_pr())
    pr_service.list_reviews = AsyncMock(
        return_value=ReviewListResponse(
            items=[
                ReviewResponse(
                    id=PROJECT_UUID,
                    pull_request_id=PROJECT_UUID,
                    reviewer_id=AUTHOR_ID,
                    reviewer=PRUser(id=AUTHOR_ID, name=AUTHOR_NAME, email=AUTHOR_EMAIL),
                    status="approved",
                    body=BODY,
                    created_at=NOW,
                )
            ],
            total=1,
        )
    )
    pr_service.list_comments = AsyncMock(
        return_value=CommentListResponse(items=[_comment([_comment()])], total=1)
    )
    pr_service.get_pr_commits = AsyncMock(
        return_value=PRCommitListResponse(
            items=[
                PRCommit(
                    hash="abc123",
                    short_hash="abc",
                    message=COMMIT_MESSAGE,
                    author_name=AUTHOR_NAME,
                    author_email=AUTHOR_EMAIL,
                    timestamp=NOW,
                )
            ],
            total=1,
        )
    )

    git = MagicMock()
    git.repository_exists.return_value = True
    git.get_default_branch.return_value = "main"
    git.get_history.return_value = [
        SimpleNamespace(
            hash="abc123",
            short_hash="abc",
            message=COMMIT_MESSAGE,
            author_name=AUTHOR_NAME,
            author_email=AUTHOR_EMAIL,
            timestamp=NOW.isoformat(),
            is_merge=False,
            merged_branch=None,
            parent_hashes=[],
        )
    ]
    git.list_branches.return_value = [
        SimpleNamespace(
            name="feature",
            is_current=False,
            is_default=False,
            commit_hash="abc123",
            commit_message=COMMIT_MESSAGE,
            commit_date=NOW,
            commits_ahead=1,
            commits_behind=0,
            remote_commits_ahead=None,
            remote_commits_behind=None,
        )
    ]

    changes = MagicMock()
    changes.get_entity_history = AsyncMock(
        return_value=EntityHistoryResponse(
            entity_iri="http://example.org/Contract", events=[_event()], total=1
        )
    )
    changes.get_activity = AsyncMock(
        return_value=ProjectActivity(
            daily_counts=[ActivityDay(date="2026-12-05", count=3)],
            total_events=3,
            top_editors=[TopEditor(user_id=AUTHOR_ID, user_name=AUTHOR_NAME, edit_count=3)],
        )
    )
    changes.get_contributors = AsyncMock(
        return_value=[
            ContributorStats(
                user_id=AUTHOR_ID,
                user_name=AUTHOR_NAME,
                create_count=1,
                update_count=2,
                delete_count=0,
                total_count=3,
                last_active_at=NOW.isoformat(),
            )
        ]
    )

    run = SimpleNamespace(
        id=PROJECT_UUID,
        project_id=PROJECT_UUID,
        created_at=NOW,
        triggered_by=AUTHOR_ID,
        trigger_type="manual",
        report_json=json.dumps(
            {
                "original_format": "turtle",
                "original_filename": "ontology.ttl",
                "original_size_bytes": 1,
                "normalized_size_bytes": 1,
                "triple_count": 1,
                "prefixes_before": [],
                "prefixes_after": [],
                "prefixes_removed": [],
                "prefixes_added": [],
                "format_converted": False,
                "notes": [],
            }
        ),
        is_dry_run=False,
        commit_hash="abc123",
    )
    norm_service = MagicMock()
    norm_service.get_normalization_history = AsyncMock(return_value=[run])
    norm_service.get_normalization_run = AsyncMock(return_value=run)

    return SimpleNamespace(
        project=project_service, pr=pr_service, git=git, changes=changes, norm=norm_service
    )


def _session(user: CurrentUser | None) -> AsyncMock:
    session = AsyncMock(spec=AsyncSession)
    # The membership probe behind the SeesIdentity dependency.
    session.scalar = AsyncMock(return_value=bool(user and user.id in ROLES))
    meta = SimpleNamespace(
        branch_name="feature", created_by_id=AUTHOR_ID, created_by_name=AUTHOR_NAME
    )
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    result.scalars.return_value.all.return_value = [meta]
    result.all.return_value = []
    session.execute = AsyncMock(return_value=result)
    return session


@pytest.fixture
def as_caller(services: SimpleNamespace) -> Iterator[Any]:
    def install(user: CurrentUser | None) -> TestClient:
        services.project.get = AsyncMock(return_value=_project(user))
        services.project.list_accessible = AsyncMock(
            return_value=ProjectListResponse(
                items=[_project(user)], total=1, unfiltered_total=1, skip=0, limit=20
            )
        )
        session = _session(user)

        async def db() -> Any:
            yield session

        async def optional() -> CurrentUser | None:
            return user

        async def required() -> CurrentUser:
            assert user is not None
            return user

        async def with_token() -> tuple[CurrentUser, str]:
            assert user is not None
            return user, "token"

        app.dependency_overrides.update(
            {
                get_db: db,
                get_current_user_optional: optional,
                get_current_user: required,
                get_current_user_with_token: with_token,
                project_routes.get_service: lambda: services.project,
                project_routes.get_git: lambda: services.git,
                pr_routes.get_service: lambda: services.pr,
                get_change_events: lambda: services.changes,
                normalization_routes.get_service: lambda: services.project,
                normalization_routes.get_norm_service: lambda: services.norm,
            }
        )
        return TestClient(app, raise_server_exceptions=True)

    with (
        patch("ontokit.core.auth.settings") as settings,
        patch(
            "ontokit.api.routes.analytics.get_project_service",
            lambda _db: services.project,
        ),
    ):
        settings.superadmin_ids = [ROOT.id]
        yield install
    app.dependency_overrides.clear()


def _assert_identity(body: str, *, visible: bool, shown: tuple[str, ...] = IDENTITY) -> None:
    """A redacted body holds no identity token; a member body holds the route's own."""
    if visible:
        for token in shown:
            assert token in body, f"{token!r} missing for a member"
    else:
        for token in IDENTITY:
            assert token not in body, f"{token!r} leaked to a redacted reader"


ID_NAME_EMAIL = (AUTHOR_ID, AUTHOR_NAME, AUTHOR_EMAIL)
ID_NAME = (AUTHOR_ID, AUTHOR_NAME)
GIT_AUTHOR = (AUTHOR_NAME, AUTHOR_EMAIL, CO_AUTHOR_EMAIL)


# ---- every route, every caller ---------------------------------------------

HISTORY = "/analytics/entity/http%3A%2F%2Fexample.org%2FContract/history"
ROUTES = [
    pytest.param("/pull-requests", ID_NAME_EMAIL, id="pull-requests"),
    pytest.param("/pull-requests/1", ID_NAME_EMAIL, id="pull-request"),
    pytest.param("/pull-requests/1/reviews", ID_NAME_EMAIL, id="reviews"),
    pytest.param("/pull-requests/1/comments", ID_NAME_EMAIL, id="comments"),
    pytest.param("/pull-requests/1/commits", GIT_AUTHOR, id="pr-commits"),
    pytest.param("/revisions", GIT_AUTHOR, id="revisions"),
    pytest.param("/branches", (*ID_NAME, CO_AUTHOR_EMAIL), id="branches"),
    pytest.param(HISTORY, ID_NAME, id="history"),
    pytest.param("/analytics/activity", ID_NAME, id="activity"),
    pytest.param("/analytics/contributors", ID_NAME, id="contributors"),
    pytest.param("", ID_NAME_EMAIL, id="project"),
    pytest.param("/normalization/history", (AUTHOR_ID,), id="normalization-history"),
    pytest.param(f"/normalization/runs/{PROJECT_ID}", (AUTHOR_ID,), id="normalization-run"),
]


@pytest.mark.parametrize(("path", "shown"), ROUTES)
@pytest.mark.parametrize(("user", "visible"), PERSONAS)
def test_route_shows_identity_only_to_members(
    as_caller: Any, path: str, shown: tuple[str, ...], user: CurrentUser | None, visible: bool
) -> None:
    response = as_caller(user).get(BASE + path)
    assert response.status_code == 200, response.text
    _assert_identity(response.text, visible=visible, shown=shown)


@pytest.mark.parametrize(("user", "visible"), PERSONAS)
def test_project_list_shows_owner_only_to_members(
    as_caller: Any, user: CurrentUser | None, visible: bool
) -> None:
    response = as_caller(user).get("/api/v1/projects")
    assert response.status_code == 200, response.text
    _assert_identity(response.text, visible=visible, shown=ID_NAME_EMAIL)
    item = response.json()["items"][0]
    assert "owner_id" in item and "owner" in item
    assert (item["owner_id"] is not None) is visible


@pytest.mark.parametrize(("user", "visible"), SIGNED_IN)
def test_members_hidden_from_signed_in_non_members(
    as_caller: Any, user: CurrentUser, visible: bool
) -> None:
    response = as_caller(user).get(BASE + "/members")
    assert response.status_code == 200, response.text
    _assert_identity(response.text, visible=visible, shown=ID_NAME_EMAIL)
    body = response.json()
    assert body["total"] == 1
    assert len(body["items"]) == (1 if visible else 0)


# ---- shapes: fields stay present, work product stays ------------------------


@pytest.mark.parametrize("user", [ANON, STRANGER], ids=["signed-out", "non-member"])
def test_redacted_shapes_keep_fields_and_content(as_caller: Any, user: CurrentUser | None) -> None:
    client = as_caller(user)

    pr = client.get(BASE + "/pull-requests/1").json()
    assert (pr["author_id"], pr["author"], pr["merged_by"], pr["merged_by_user"]) == (
        None,
        None,
        None,
        None,
    )
    assert (pr["title"], pr["description"], pr["status"]) == (TITLE, BODY, "merged")

    review = client.get(BASE + "/pull-requests/1/reviews").json()["items"][0]
    assert (review["reviewer_id"], review["reviewer"], review["body"]) == (None, None, BODY)
    assert review["status"] == "approved"

    comment = client.get(BASE + "/pull-requests/1/comments").json()["items"][0]
    reply = comment["replies"][0]
    assert (comment["author_id"], comment["author"], comment["body"]) == (None, None, BODY)
    assert (reply["author_id"], reply["author"], reply["body"]) == (None, None, BODY)

    for commit in [
        client.get(BASE + "/pull-requests/1/commits").json()["items"][0],
        client.get(BASE + "/revisions").json()["commits"][0],
    ]:
        assert (commit["author_name"], commit["author_email"]) == (None, None)
        assert commit["message"] == "Add contract classes"
        assert commit["hash"] == "abc123"

    branch = client.get(BASE + "/branches").json()["items"][0]
    assert (branch["created_by_id"], branch["created_by_name"]) == (None, None)
    assert branch["commit_message"] == "Add contract classes"

    event = client.get(BASE + HISTORY).json()["events"][0]
    assert (event["user_id"], event["user_name"], event["event_type"]) == (None, None, "update")

    activity = client.get(BASE + "/analytics/activity").json()
    assert activity["top_editors"] == []
    assert activity["total_events"] == 3
    assert activity["daily_counts"] == [{"date": "2026-12-05", "count": 3}]

    assert client.get(BASE + "/analytics/contributors").json() == []

    project = client.get(BASE).json()
    assert (project["owner_id"], project["owner"], project["name"]) == (
        None,
        None,
        "Public ontology",
    )

    run = client.get(f"{BASE}/normalization/runs/{PROJECT_ID}").json()
    assert run["triggered_by"] is None
    assert run["trigger_type"] == "manual"


# ---- identity-confirming filters ------------------------------------------


@pytest.mark.parametrize(("user", "visible"), PERSONAS)
def test_author_filter_requires_membership(
    as_caller: Any, services: SimpleNamespace, user: CurrentUser | None, visible: bool
) -> None:
    response = as_caller(user).get(BASE + "/pull-requests", params={"author_id": AUTHOR_ID})
    assert response.status_code == (200 if visible else 403)
    if not visible:
        services.pr.list_pull_requests.assert_not_awaited()


# ---- caches: the service's objects stay whole -------------------------------


def test_redaction_never_mutates_the_service_objects(
    as_caller: Any, services: SimpleNamespace
) -> None:
    listing = PRListResponse(items=[_pr()], total=1, skip=0, limit=20)
    services.pr.list_pull_requests = AsyncMock(return_value=listing)
    as_caller(STRANGER).get(BASE + "/pull-requests")
    assert listing.items[0].author_id == AUTHOR_ID
    assert listing.items[0].author is not None
    assert listing.items[0].author.email == AUTHOR_EMAIL


# ---- commit message trailers -------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Fix label", "Fix label"),
        (
            "Fix label\n\nSigned-off-by: Ada <ada@example.org>\nCo-authored-by: B <b@x.io>\n",
            "Fix label",
        ),
        ("Fix label\n\nRefs: #12\n", "Fix label\n\nRefs: #12\n"),
        ("Ask ada@example.org first", f"Ask {EMAIL_PLACEHOLDER} first"),
        ("Merge branch 'x'\n\nReviewed-by: ada@example.org", "Merge branch 'x'"),
        # CRLF line endings and case variants.
        (
            "Fix label\r\n\r\nSIGNED-OFF-BY: Ada <ada@example.org>\r\n"
            "co-authored-by: B <b@x.io>\r\n",
            "Fix label",
        ),
        # A person trailer goes even without an email address.
        ("Fix label\n\nCo-authored-by: Ada Lovelace\n", "Fix label"),
        ("Fix label\n\nCc: Ada Lovelace\nRefs: #12", "Fix label\n\nRefs: #12"),
        # An address with no dotted domain still counts inside angle brackets.
        ("Fix label\n\nFrom-host: <root@buildhost>\n", "Fix label"),
        ("Built by <root@buildhost> today", f"Built by {EMAIL_PLACEHOLDER} today"),
        # Ordinary content stays: a colon line with no person or email, and text
        # that only mentions a trailer word.
        (
            "Note: see https://example.org/a\nSigned-off-by handling is unchanged",
            "Note: see https://example.org/a\nSigned-off-by handling is unchanged",
        ),
        ("Use x <y> for z", "Use x <y> for z"),
    ],
)
def test_commit_message_loses_email_trailers(message: str, expected: str) -> None:
    assert redact_commit_message(message) == expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        pytest.param(
            "Contact: ada@example.org for the glossary\n",
            f"Contact: {EMAIL_PLACEHOLDER} for the glossary\n",
            id="single-line-subject",
        ),
        pytest.param(
            "Update glossary\nContact: ada@example.org\n",
            f"Update glossary\nContact: {EMAIL_PLACEHOLDER}\n",
            id="without-footer-separator",
        ),
        pytest.param(
            "Update glossary\n\nContext: imported labels\nSee the glossary for details.\n"
            "Reviewed-by: Ada Lovelace\nContact: ada@example.org",
            f"Update glossary\n\nContext: imported labels\nSee the glossary for details.\n"
            f"Contact: {EMAIL_PLACEHOLDER}",
            id="final-paragraph-with-prose",
        ),
        pytest.param(
            "Update glossary\n\nContact: ada@example.org\nContext: imported labels\n\n"
            "Refs: #12\nNotify: build@example.org\nCo-authored-by: B\nChange-Id: I123\n",
            f"Update glossary\n\nContact: {EMAIL_PLACEHOLDER}\nContext: imported labels\n\n"
            "Refs: #12\nChange-Id: I123",
            id="trailer-like-prose-and-mixed-footer",
        ),
        pytest.param(
            "Update glossary\r\n\r\nContact: <root@buildhost> for the import\r\n \t\r\n"
            "From-host: <root@buildhost>\r\nRefs: #12\r\n\r\n",
            f"Update glossary\r\n\r\nContact: {EMAIL_PLACEHOLDER} for the import\r\n \t\r\n"
            "Refs: #12",
            id="crlf-with-whitespace-separator",
        ),
    ],
)
def test_commit_message_preserves_email_bearing_prose(message: str, expected: str) -> None:
    assert redact_commit_message(message) == expected
