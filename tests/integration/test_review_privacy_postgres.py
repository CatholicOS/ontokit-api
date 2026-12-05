"""Reviewer privacy on a public project, with the real project service and caches.

Owner decision, 2026-12-04: "hide comments and user IDs from signed-out readers;
they still see the changes and whether each was accepted or rejected."
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.api.routes.compare import get_git
from ontokit.core.auth import CurrentUser, get_current_user, get_current_user_optional
from ontokit.core.database import get_db
from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.main import app
from ontokit.models.project import Project, ProjectMember
from ontokit.services.compare_service import compare_cache
from tests.integration.conftest import needs_db

pytestmark = [pytest.mark.integration, needs_db]

SECRET = "Rejected because of the Johnson matter"
ORIGINAL = b"""@prefix : <http://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
:Contract a owl:Class ; rdfs:label "Contract"@en .
"""
DRAFT = ORIGINAL + b':Contract rdfs:label "Contrato"@es .\n'

EDITOR = CurrentUser(id="priv-editor", name="Editor", roles=[])
VIEWER = CurrentUser(id="priv-viewer", name="Viewer", roles=[])
STRANGER = CurrentUser(id="priv-stranger", name="Stranger", roles=[])


@pytest_asyncio.fixture
async def public_project(
    real_db_session: AsyncSession, tmp_path: Path
) -> AsyncIterator[tuple[Project, str]]:
    project_id = uuid4()
    real_db_session.add(
        Project(
            id=project_id,
            name="Privacy test ontology",
            owner_id=EDITOR.id,
            is_public=True,
            source_file_path=f"projects/{project_id}/ontology.ttl",
        )
    )
    real_db_session.add_all(
        [
            ProjectMember(project_id=project_id, user_id=EDITOR.id, role="editor"),
            ProjectMember(project_id=project_id, user_id=VIEWER.id, role="viewer"),
        ]
    )
    await real_db_session.commit()
    git = BareGitRepositoryService(base_path=str(tmp_path))
    git.initialize_repository(
        project_id=project_id,
        ontology_content=ORIGINAL,
        filename="ontology.ttl",
        author_name="T",
        author_email="t@example.com",
        project_name="Privacy",
    )
    git.create_branch(project_id, "draft", "main")
    git.commit_changes(
        project_id=project_id,
        ontology_content=DRAFT,
        filename="ontology.ttl",
        message="draft",
        branch_name="draft",
    )
    app.dependency_overrides[get_git] = lambda: git
    compare_cache.clear()
    try:
        yield await real_db_session.get(Project, project_id), f"/api/v1/projects/{project_id}"  # type: ignore[misc]
    finally:
        app.dependency_overrides.clear()
        compare_cache.clear()
        await real_db_session.rollback()
        await real_db_session.execute(delete(Project).where(Project.id == project_id))
        await real_db_session.commit()


def _client(db: AsyncSession) -> httpx.AsyncClient:
    async def override_db() -> AsyncIterator[AsyncSession]:
        yield db

    app.dependency_overrides[get_db] = override_db
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _as(user: CurrentUser | None) -> None:
    async def optional() -> CurrentUser | None:
        return user

    async def required() -> CurrentUser:
        assert user is not None
        return user

    app.dependency_overrides[get_current_user_optional] = optional
    app.dependency_overrides[get_current_user] = required


def _mark(body: dict[str, Any], change: str) -> dict[str, Any]:
    return next(i for i in body["items"] if i["change_id"] == change)["decision"]


@pytest.mark.asyncio
async def test_audiences_never_share_a_cached_body(
    real_db_session: AsyncSession, public_project: tuple[Project, str]
) -> None:
    _, base = public_project
    client = _client(real_db_session)
    params = {"base": "main", "head": "draft"}

    _as(EDITOR)
    listing = (await client.get(f"{base}/compare", params=params)).json()
    change = next(i for i in listing["items"] if i["language"] == "es")["change_id"]
    put = await client.put(
        f"{base}/compare/decisions",
        json={
            **params,
            "base_sha": listing["base_sha"],
            "head_sha": listing["head_sha"],
            "decisions": [{"change_id": change, "decision": "rejected", "comment": SECRET}],
        },
    )
    assert put.status_code == 200, put.text

    async def read(user: CurrentUser | None) -> dict[str, dict[str, Any]]:
        _as(user)
        out = {}
        for name, url, extra in (
            ("compare", f"{base}/compare", {}),
            ("decisions", f"{base}/compare/decisions", {}),
            ("next", f"{base}/compare/next", {"decision": "rejected"}),
            ("tree", f"{base}/compare/tree", {}),
        ):
            response = await client.get(url, params={**params, **extra})
            assert response.status_code == 200, (name, response.text)
            out[name] = response.json()
        return out

    def comment_of(bodies: dict[str, dict[str, Any]]) -> list[object]:
        return [
            _mark(bodies["compare"], change)["comment"],
            bodies["decisions"]["items"][0]["comment"],
            bodies["next"]["change"]["decision"]["comment"],
        ]

    # Warm every cache as a member, then read as each audience, then a member again.
    assert comment_of(await read(EDITOR)) == [SECRET] * 3
    for user in (None, STRANGER):
        bodies = await read(user)
        assert comment_of(bodies) == [None] * 3
        assert _mark(bodies["compare"], change)["decision"] == "rejected"
        assert bodies["decisions"]["items"][0]["decision"] == "rejected"
        assert bodies["decisions"]["items"][0]["user_id"] is None
        text = str(bodies)
        assert SECRET not in text and EDITOR.id not in text
    assert comment_of(await read(VIEWER)) == [SECRET] * 3
    assert (await read(VIEWER))["decisions"]["items"][0]["user_id"] == EDITOR.id
    assert comment_of(await read(EDITOR)) == [SECRET] * 3
    await client.aclose()
