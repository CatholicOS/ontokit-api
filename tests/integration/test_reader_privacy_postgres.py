"""Identity privacy on the older public-project routes, with real services.

Owner decision, 2026-12-05: "Hide author names and emails from signed-out
readers on the older public-project pages (pull requests, revision history,
branches, activity, contributors)", emails first.

An editor reads every route first, so any per-process cache and the session's
identity map hold full rows. A signed-out caller and a signed-in non-member
then read the same routes and must receive no name, email, or user ID; a
viewer and the editor read again and still receive them. A private project
keeps refusing both redacted audiences.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.api.routes import projects as project_routes
from ontokit.api.routes import pull_requests as pr_routes
from ontokit.core.auth import (
    CurrentUser,
    get_current_user,
    get_current_user_optional,
    get_current_user_with_token,
)
from ontokit.core.database import get_db
from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.main import app
from ontokit.models.branch_metadata import BranchMetadata
from ontokit.models.change_event import EntityChangeEvent
from ontokit.models.normalization import NormalizationRun
from ontokit.models.project import Project, ProjectMember
from ontokit.models.pull_request import PullRequest, PullRequestComment, PullRequestReview
from ontokit.services.pull_request_service import PullRequestService
from tests.integration.conftest import needs_db

pytestmark = [pytest.mark.integration, needs_db]

EDITOR = CurrentUser(id="rp-editor-subject", name="Edna Editor", roles=[])
VIEWER = CurrentUser(id="rp-viewer-subject", name="Vic Viewer", roles=[])
STRANGER = CurrentUser(id="rp-stranger-subject", name="Stan Stranger", roles=[])
EDITOR_EMAIL = "edna.editor@example.org"
CO_AUTHOR_EMAIL = "carl.coauthor@example.org"
IDENTITY = (EDITOR.id, "Edna Editor", EDITOR_EMAIL, CO_AUTHOR_EMAIL)

ORIGINAL = b"""@prefix : <http://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
:Contract a owl:Class .
"""
FEATURE = ORIGINAL + b":Lease a owl:Class .\n"
MESSAGE = f"Add Lease\n\nCo-authored-by: Carl <{CO_AUTHOR_EMAIL}>\n"
ENTITY = "http://example.org/onto#Lease"
REPORT = {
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


async def _seed(db: AsyncSession, git: BareGitRepositoryService, *, public: bool) -> UUID:
    project_id = uuid4()
    db.add(
        Project(
            id=project_id,
            name="Reader privacy ontology",
            owner_id=EDITOR.id,
            is_public=public,
            source_file_path=f"projects/{project_id}/ontology.ttl",
        )
    )
    db.add_all(
        [
            ProjectMember(project_id=project_id, user_id=EDITOR.id, role="editor"),
            ProjectMember(project_id=project_id, user_id=VIEWER.id, role="viewer"),
        ]
    )
    await db.flush()
    git.initialize_repository(
        project_id=project_id,
        ontology_content=ORIGINAL,
        filename="ontology.ttl",
        author_name="Edna Editor",
        author_email=EDITOR_EMAIL,
        project_name="Reader privacy",
    )
    git.create_branch(project_id, "feature", "main")
    git.commit_changes(
        project_id=project_id,
        ontology_content=FEATURE,
        filename="ontology.ttl",
        message=MESSAGE,
        author_name="Edna Editor",
        author_email=EDITOR_EMAIL,
        branch_name="feature",
    )
    pr = PullRequest(
        project_id=project_id,
        pr_number=1,
        title="Add Lease",
        description="Adds the Lease class.",
        source_branch="feature",
        target_branch="main",
        author_id=EDITOR.id,
        author_name="Edna Editor",
        author_email=EDITOR_EMAIL,
    )
    db.add(pr)
    await db.flush()
    parent = PullRequestComment(
        pull_request_id=pr.id,
        author_id=EDITOR.id,
        author_name="Edna Editor",
        author_email=EDITOR_EMAIL,
        body="Looks right.",
    )
    db.add(parent)
    db.add(
        PullRequestReview(
            pull_request_id=pr.id, reviewer_id=EDITOR.id, status="approved", body="Approve."
        )
    )
    await db.flush()
    db.add(
        PullRequestComment(
            pull_request_id=pr.id,
            author_id=EDITOR.id,
            author_name="Edna Editor",
            author_email=EDITOR_EMAIL,
            body="Reply.",
            parent_id=parent.id,
        )
    )
    db.add(
        BranchMetadata(
            project_id=project_id,
            branch_name="feature",
            created_by_id=EDITOR.id,
            created_by_name="Edna Editor",
        )
    )
    db.add(
        EntityChangeEvent(
            project_id=project_id,
            branch="main",
            entity_iri=ENTITY,
            entity_type="class",
            event_type="create",
            user_id=EDITOR.id,
            user_name="Edna Editor",
            commit_hash="0" * 40,
            changed_fields=[],
            created_at=datetime.now(UTC),
        )
    )
    db.add(
        NormalizationRun(
            project_id=project_id,
            triggered_by=EDITOR.id,
            trigger_type="manual",
            report_json=json.dumps(REPORT),
            original_format="turtle",
            original_size_bytes=1,
            normalized_size_bytes=1,
            triple_count=1,
        )
    )
    await db.commit()
    return project_id


@pytest_asyncio.fixture
async def projects(
    real_db_session: AsyncSession, tmp_path: Path
) -> AsyncIterator[tuple[UUID, UUID, httpx.AsyncClient]]:
    git = BareGitRepositoryService(base_path=str(tmp_path))
    public_id = await _seed(real_db_session, git, public=True)
    private_id = await _seed(real_db_session, git, public=False)
    real_db_session.expunge_all()

    async def override_db() -> AsyncIterator[AsyncSession]:
        yield real_db_session

    def pr_service(
        db: Annotated[AsyncSession, Depends(get_db)],
    ) -> PullRequestService:
        return PullRequestService(db, git_service=git)

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[project_routes.get_git] = lambda: git
    app.dependency_overrides[pr_routes.get_service] = pr_service
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    try:
        yield public_id, private_id, client
    finally:
        await client.aclose()
        app.dependency_overrides.clear()
        await real_db_session.rollback()
        await real_db_session.execute(
            delete(Project).where(Project.id.in_([public_id, private_id]))
        )
        await real_db_session.commit()


def _as(user: CurrentUser | None) -> None:
    async def optional() -> CurrentUser | None:
        return user

    async def required() -> CurrentUser:
        assert user is not None
        return user

    async def with_token() -> tuple[CurrentUser, str]:
        assert user is not None
        return user, ""

    app.dependency_overrides[get_current_user_optional] = optional
    app.dependency_overrides[get_current_user] = required
    app.dependency_overrides[get_current_user_with_token] = with_token


def _paths(project_id: UUID) -> list[str]:
    base = f"/api/v1/projects/{project_id}"
    return [
        base,
        f"{base}/pull-requests",
        f"{base}/pull-requests/1",
        f"{base}/pull-requests/1/reviews",
        f"{base}/pull-requests/1/comments",
        f"{base}/pull-requests/1/commits",
        f"{base}/revisions",
        f"{base}/branches",
        f"{base}/analytics/entity/{ENTITY.replace('#', '%23')}/history",
        f"{base}/analytics/activity",
        f"{base}/analytics/contributors",
        f"{base}/normalization/history",
    ]


async def _read_all(client: httpx.AsyncClient, project_id: UUID) -> str:
    bodies = []
    for path in _paths(project_id):
        response = await client.get(path)
        assert response.status_code == 200, (path, response.text)
        bodies.append(response.text)
    run_id = json.loads(bodies[-1])["items"][0]["id"]
    run = await client.get(f"/api/v1/projects/{project_id}/normalization/runs/{run_id}")
    assert run.status_code == 200, run.text
    bodies.append(run.text)
    listing = await client.get("/api/v1/projects", params={"filter": "public", "limit": 100})
    assert listing.status_code == 200, listing.text
    mine = [p for p in listing.json()["items"] if p["id"] == str(project_id)]
    assert mine, "public project missing from the listing"
    bodies.append(json.dumps(mine))
    return "\n".join(bodies)


@pytest.mark.asyncio
async def test_redacted_readers_never_see_identity_after_a_member_warms_caches(
    projects: tuple[UUID, UUID, httpx.AsyncClient],
) -> None:
    public_id, _, client = projects

    _as(EDITOR)
    warm = await _read_all(client, public_id)
    for token in IDENTITY:
        assert token in warm, f"{token!r} missing for the editor"

    for user in (None, STRANGER):
        _as(user)
        text = await _read_all(client, public_id)
        for token in IDENTITY:
            assert token not in text, f"{token!r} leaked to {user and user.id}"
        assert "Add Lease" in text and "Looks right." in text and "Approve." in text
        filtered = await client.get(
            f"/api/v1/projects/{public_id}/pull-requests", params={"author_id": EDITOR.id}
        )
        assert filtered.status_code == 403

    _as(STRANGER)
    members = await client.get(f"/api/v1/projects/{public_id}/members")
    assert members.status_code == 200, members.text
    assert members.json()["items"] == [] and members.json()["total"] == 2

    for user in (VIEWER, EDITOR):
        _as(user)
        text = await _read_all(client, public_id)
        for token in (EDITOR.id, "Edna Editor", EDITOR_EMAIL):
            assert token in text, f"{token!r} missing for {user.id} after redacted reads"
        assert len((await client.get(f"/api/v1/projects/{public_id}/members")).json()["items"]) == 2


@pytest.mark.asyncio
async def test_private_project_still_refuses_redacted_readers(
    projects: tuple[UUID, UUID, httpx.AsyncClient],
) -> None:
    _, private_id, client = projects
    for user in (None, STRANGER):
        _as(user)
        for path in _paths(private_id):
            response = await client.get(path)
            assert response.status_code == 403, (path, user, response.status_code)
            for token in IDENTITY:
                assert token not in response.text
    _as(STRANGER)
    assert (await client.get(f"/api/v1/projects/{private_id}/members")).status_code == 403
    _as(VIEWER)
    text = await _read_all_private(client, private_id)
    assert EDITOR_EMAIL in text


async def _read_all_private(client: httpx.AsyncClient, project_id: UUID) -> str:
    bodies = []
    for path in _paths(project_id):
        response = await client.get(path)
        assert response.status_code == 200, (path, response.text)
        bodies.append(response.text)
    return "\n".join(bodies)


SUPERADMIN = CurrentUser(id="rp-superadmin-subject", name="Sue Super", roles=[])


@pytest.mark.asyncio
async def test_superadmin_sees_and_auth_disabled_reader_does_not(
    projects: tuple[UUID, UUID, httpx.AsyncClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    public_id, _, client = projects
    monkeypatch.setattr("ontokit.core.config.settings.superadmin_user_ids", SUPERADMIN.id)

    _as(SUPERADMIN)
    text = await _read_all(client, public_id)
    for token in (EDITOR.id, "Edna Editor", EDITOR_EMAIL):
        assert token in text, f"{token!r} missing for the superadmin"
    assert len((await client.get(f"/api/v1/projects/{public_id}/members")).json()["items"]) == 2

    # AUTH_MODE=disabled: the real dependencies hand out the shared browse identity.
    for dependency in (get_current_user_optional, get_current_user, get_current_user_with_token):
        app.dependency_overrides.pop(dependency, None)
    monkeypatch.setattr("ontokit.core.auth.settings.auth_mode", "disabled")
    text = await _read_all(client, public_id)
    for token in IDENTITY:
        assert token not in text, f"{token!r} leaked under AUTH_MODE=disabled"
    members = await client.get(f"/api/v1/projects/{public_id}/members")
    assert members.status_code == 200, members.text
    assert members.json()["items"] == []
    found = await client.get(
        "/api/v1/users/search", params={"q": "edna", "project_id": str(public_id)}
    )
    assert found.status_code == 403


@pytest.mark.asyncio
async def test_deep_reply_threads_load_in_one_query_per_level(
    projects: tuple[UUID, UUID, httpx.AsyncClient], real_db_session: AsyncSession
) -> None:
    """Replies nest past two levels without lazy loads, and every level is redacted."""
    from sqlalchemy import event, select

    public_id, _, client = projects
    pr = await real_db_session.scalar(
        select(PullRequest).where(PullRequest.project_id == public_id)
    )
    assert pr is not None
    parent_id = await real_db_session.scalar(
        select(PullRequestComment.id).where(
            PullRequestComment.pull_request_id == pr.id,
            PullRequestComment.body == "Reply.",
        )
    )
    parent_id_root = parent_id
    depth = 6
    for level in range(depth):
        reply = PullRequestComment(
            pull_request_id=pr.id,
            author_id=EDITOR.id,
            author_name="Edna Editor",
            author_email=EDITOR_EMAIL,
            body=f"Level {level}.",
            parent_id=parent_id,
        )
        real_db_session.add(reply)
        await real_db_session.flush()
        parent_id = reply.id
    # Siblings at the second level: a per-row lazy load would add a query each.
    for sibling in range(5):
        real_db_session.add(
            PullRequestComment(
                pull_request_id=pr.id,
                author_id=EDITOR.id,
                author_name="Edna Editor",
                author_email=EDITOR_EMAIL,
                body=f"Sibling {sibling}.",
                parent_id=parent_id_root,
            )
        )
    await real_db_session.commit()
    real_db_session.expunge_all()

    statements: list[str] = []

    def count(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        if "pull_request_comments" in statement:
            statements.append(statement)

    sync_engine = real_db_session.bind.sync_engine  # type: ignore[union-attr]
    event.listen(sync_engine, "before_cursor_execute", count)
    try:
        for user, visible in ((EDITOR, True), (None, False)):
            _as(user)
            statements.clear()
            response = await client.get(f"/api/v1/projects/{public_id}/pull-requests/1/comments")
            assert response.status_code == 200, response.text
            node = response.json()["items"][0]
            levels = 0
            while node["replies"]:
                for reply in node["replies"]:
                    assert (reply["author_id"] is not None) is visible
                    assert (reply["author"] is not None) is visible
                # Follow the chain; reply order within a level is not asserted.
                node = next(
                    r for r in node["replies"] if r["replies"] or r["body"].startswith("Level")
                )
                levels += 1
            assert levels == depth + 1
            assert node["body"] == f"Level {depth - 1}."
            # One query for the roots, one selectin query per reply level, one
            # empty probe below the deepest level, and the PR's comment count:
            # linear in depth, independent of how many replies share a level.
            assert len(statements) <= levels + 3, len(statements)
            if not visible:
                for token in IDENTITY:
                    assert token not in response.text
    finally:
        event.remove(sync_engine, "before_cursor_execute", count)


@pytest.mark.asyncio
async def test_project_list_redacts_per_project_when_membership_is_mixed(
    projects: tuple[UUID, UUID, httpx.AsyncClient], real_db_session: AsyncSession
) -> None:
    """One listing holds a project the caller belongs to and one it does not."""
    public_id, private_id, client = projects
    real_db_session.add(ProjectMember(project_id=private_id, user_id=STRANGER.id, role="viewer"))
    await real_db_session.commit()
    real_db_session.expunge_all()

    _as(STRANGER)
    listing = await client.get("/api/v1/projects", params={"limit": 100})
    assert listing.status_code == 200, listing.text
    items = {item["id"]: item for item in listing.json()["items"]}
    assert items[str(private_id)]["owner_id"] == EDITOR.id
    assert items[str(public_id)]["owner_id"] is None
    assert items[str(public_id)]["owner"] is None
