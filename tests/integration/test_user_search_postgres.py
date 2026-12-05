"""User search is for project administrators only, with real PostgreSQL.

Owner decision, 2026-12-05: "Restrict user search to project administrators."
The search feeds the add-member autocomplete and returns other accounts' names
and emails, so only a caller who may add members to the named project (its
owner or admins, or a superadmin) may run it. Everyone else gets 403 before the
directory lookup runs.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.core.auth import CurrentUser, get_current_user, get_current_user_optional
from ontokit.core.database import get_db
from ontokit.main import app
from ontokit.models.project import Project, ProjectMember
from ontokit.services.user_service import UserService, get_user_service
from tests.integration.conftest import needs_db

pytestmark = [pytest.mark.integration, needs_db]

OWNER = CurrentUser(id="us-owner-subject", name="Olive Owner", roles=[])
ADMIN = CurrentUser(id="us-admin-subject", name="Adam Admin", roles=[])
EDITOR = CurrentUser(id="us-editor-subject", name="Edna Editor", roles=[])
VIEWER = CurrentUser(id="us-viewer-subject", name="Vic Viewer", roles=[])
STRANGER = CurrentUser(id="us-stranger-subject", name="Stan Stranger", roles=[])
SUPERADMIN = CurrentUser(id="us-superadmin-subject", name="Sue Super", roles=[])
HIT = {"id": "u1", "username": "alice", "display_name": "Alice", "email": "alice@example.org"}


@pytest_asyncio.fixture
async def search_env(
    real_db_session: AsyncSession,
) -> AsyncIterator[tuple[UUID, httpx.AsyncClient, AsyncMock]]:
    project_id = uuid4()
    real_db_session.add(
        Project(
            id=project_id,
            name="User search ontology",
            owner_id=OWNER.id,
            is_public=True,
            source_file_path=f"projects/{project_id}/ontology.ttl",
        )
    )
    real_db_session.add_all(
        [
            ProjectMember(project_id=project_id, user_id=OWNER.id, role="owner"),
            ProjectMember(project_id=project_id, user_id=ADMIN.id, role="admin"),
            ProjectMember(project_id=project_id, user_id=EDITOR.id, role="editor"),
            ProjectMember(project_id=project_id, user_id=VIEWER.id, role="viewer"),
        ]
    )
    await real_db_session.commit()
    real_db_session.expunge_all()

    async def override_db() -> AsyncIterator[AsyncSession]:
        yield real_db_session

    directory = AsyncMock(spec=UserService)
    directory.search_users.return_value = ([HIT], 1)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_user_service] = lambda: directory
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    try:
        yield project_id, client, directory
    finally:
        await client.aclose()
        app.dependency_overrides.clear()
        await real_db_session.rollback()
        await real_db_session.execute(delete(Project).where(Project.id == project_id))
        await real_db_session.commit()


def _as(user: CurrentUser) -> None:
    async def current() -> CurrentUser:
        return user

    app.dependency_overrides[get_current_user] = current
    app.dependency_overrides[get_current_user_optional] = current


@pytest.mark.asyncio
async def test_only_project_administrators_search_users(
    search_env: tuple[UUID, httpx.AsyncClient, AsyncMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id, client, directory = search_env
    monkeypatch.setattr("ontokit.core.config.settings.superadmin_user_ids", SUPERADMIN.id)
    params = {"q": "alice", "project_id": str(project_id)}

    for user in (OWNER, ADMIN, SUPERADMIN):
        _as(user)
        response = await client.get("/api/v1/users/search", params=params)
        assert response.status_code == 200, (user.id, response.text)
        assert response.json()["items"] == [HIT]

    directory.search_users.reset_mock()
    for user in (EDITOR, VIEWER, STRANGER):
        _as(user)
        response = await client.get("/api/v1/users/search", params=params)
        assert response.status_code == 403, (user.id, response.text)
        assert "alice" not in response.text
    directory.search_users.assert_not_awaited()

    # Administering one project grants nothing on another.
    _as(OWNER)
    missing = await client.get(
        "/api/v1/users/search", params={"q": "alice", "project_id": str(uuid4())}
    )
    assert missing.status_code == 404
    directory.search_users.assert_not_awaited()
