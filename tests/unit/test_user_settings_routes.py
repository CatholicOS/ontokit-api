# ruff: noqa: ARG001, ARG002
"""Tests for user settings routes (GitHub token, repos, user search)."""

from __future__ import annotations

from collections.abc import Callable, Generator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.core.auth import CurrentUser, get_current_user, get_current_user_optional
from ontokit.core.database import get_db
from ontokit.main import app
from ontokit.services.github_service import GitHubService, get_github_service
from ontokit.services.project_service import ProjectService
from ontokit.services.user_service import UserService, get_user_service


class TestGetGitHubTokenStatus:
    """Tests for GET /api/v1/users/me/github-token."""

    def test_no_token_stored(self, authed_client: tuple[TestClient, AsyncMock]) -> None:
        """Returns has_token=false when user has no stored token."""
        client, mock_session = authed_client

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute.return_value = mock_result

        response = client.get("/api/v1/users/me/github-token")
        assert response.status_code == 200
        data = response.json()
        assert data["has_token"] is False
        assert data["github_username"] is None

    def test_token_exists(self, authed_client: tuple[TestClient, AsyncMock]) -> None:
        """Returns has_token=true with github_username when token exists."""
        client, mock_session = authed_client

        mock_row = Mock()
        mock_row.github_username = "octocat"

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_row
        mock_session.execute.return_value = mock_result

        response = client.get("/api/v1/users/me/github-token")
        assert response.status_code == 200
        data = response.json()
        assert data["has_token"] is True
        assert data["github_username"] == "octocat"


class TestRetiredGitHubTokenWriteEndpoints:
    """The PAT write surface is gone (U11 / R3).

    Per-user PATs are retired: all mirror operations authenticate as the system
    mirror identity, and a lay contributor should never be asked for a GitHub
    credential. These pin the removal so the endpoints cannot quietly return.
    """

    def test_save_token_route_is_gone(self, authed_client: tuple[TestClient, AsyncMock]) -> None:
        client, _ = authed_client
        response = client.post("/api/v1/users/me/github-token", json={"token": "ghp_x"})
        assert response.status_code in (404, 405)

    def test_delete_token_route_is_gone(self, authed_client: tuple[TestClient, AsyncMock]) -> None:
        client, _ = authed_client
        response = client.delete("/api/v1/users/me/github-token")
        assert response.status_code in (404, 405)

    def test_openapi_no_longer_advertises_a_write_surface(
        self, authed_client: tuple[TestClient, AsyncMock]
    ) -> None:
        client, _ = authed_client
        paths = client.get("/openapi.json").json()["paths"]
        methods = set(paths.get("/api/v1/users/me/github-token", {}))
        assert "post" not in methods
        assert "delete" not in methods
        # The read path stays for one release (KTD15).
        assert "get" in methods


class TestListGitHubRepos:
    """Tests for GET /api/v1/users/me/github-repos."""

    @patch("ontokit.api.routes.user_settings.decrypt_token", return_value="ghp_plaintoken")
    def test_list_repos_success(
        self,
        mock_decrypt: MagicMock,
        authed_client: tuple[TestClient, AsyncMock],
    ) -> None:
        """Returns repo list when token exists."""
        client, mock_session = authed_client

        mock_row = Mock()
        mock_row.encrypted_token = "encrypted-val"
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_row
        mock_session.execute.return_value = mock_result

        mock_github = AsyncMock(spec=GitHubService)
        mock_github.list_user_repos.return_value = [
            {
                "full_name": "octocat/hello-world",
                "owner": {"login": "octocat"},
                "name": "hello-world",
                "description": "A test repo",
                "private": False,
                "default_branch": "main",
                "html_url": "https://github.com/octocat/hello-world",
            }
        ]
        app.dependency_overrides[get_github_service] = lambda: mock_github

        try:
            response = client.get("/api/v1/users/me/github-repos")
            assert response.status_code == 200
            data = response.json()
            assert data["total"] == 1
            assert data["items"][0]["full_name"] == "octocat/hello-world"
        finally:
            app.dependency_overrides.pop(get_github_service, None)

    def test_list_repos_no_token(self, authed_client: tuple[TestClient, AsyncMock]) -> None:
        """Returns 400 when user has no stored token."""
        client, mock_session = authed_client

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute.return_value = mock_result

        response = client.get("/api/v1/users/me/github-repos")
        assert response.status_code == 400
        assert "No GitHub token found" in response.json()["detail"]


PROJECT_ID = "11111111-2222-3333-4444-555555555555"
SEARCH_HIT = {"id": "u1", "username": "alice", "display_name": "Alice", "email": "a@b.com"}


def _project(*, is_demo: bool = False) -> SimpleNamespace:
    members = [
        SimpleNamespace(user_id=f"{role}-id", role=role)
        for role in ("owner", "admin", "editor", "suggester", "viewer")
    ]
    return SimpleNamespace(is_demo=is_demo, is_public=True, members=members)


@pytest.fixture
def search_as() -> Generator[Callable[..., tuple[TestClient, AsyncMock]], None, None]:
    """Sign in as ``user_id`` against a project with one member per role."""
    directory = AsyncMock(spec=UserService)
    directory.search_users.return_value = ([SEARCH_HIT], 1)
    session = AsyncMock(spec=AsyncSession)

    async def _db() -> Any:
        yield session

    def _sign_in(
        user_id: str, *, project: SimpleNamespace | None = None
    ) -> tuple[TestClient, AsyncMock]:
        user = CurrentUser(id=user_id, name=user_id, roles=[])
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_current_user_optional] = lambda: user
        loader.return_value = project or _project()
        return TestClient(app, raise_server_exceptions=False), directory

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_user_service] = lambda: directory
    with patch.object(ProjectService, "_get_project", new_callable=AsyncMock) as loader:
        yield _sign_in
    app.dependency_overrides.clear()


class TestSearchUsers:
    """GET /api/v1/users/search: project administrators only (owner decision, 2026-12-05)."""

    @pytest.mark.parametrize("user_id", ["owner-id", "admin-id"])
    def test_project_owner_and_admin_may_search(
        self, search_as: Callable[..., tuple[TestClient, AsyncMock]], user_id: str
    ) -> None:
        client, directory = search_as(user_id)
        response = client.get(
            "/api/v1/users/search", params={"q": "alice", "project_id": PROJECT_ID}
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"items": [SEARCH_HIT], "total": 1}
        directory.search_users.assert_awaited_once_with(query="alice", limit=10)

    def test_superadmin_may_search_without_membership(
        self,
        search_as: Callable[..., tuple[TestClient, AsyncMock]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("ontokit.core.config.settings.superadmin_user_ids", "super-id")
        client, directory = search_as("super-id")
        response = client.get(
            "/api/v1/users/search", params={"q": "alice", "project_id": PROJECT_ID}
        )
        assert response.status_code == 200, response.text
        directory.search_users.assert_awaited_once()

    @pytest.mark.parametrize("user_id", ["editor-id", "suggester-id", "viewer-id", "stranger-id"])
    def test_non_administrators_are_refused_before_lookup(
        self, search_as: Callable[..., tuple[TestClient, AsyncMock]], user_id: str
    ) -> None:
        client, directory = search_as(user_id)
        response = client.get(
            "/api/v1/users/search", params={"q": "alice", "project_id": PROJECT_ID}
        )
        assert response.status_code == 403
        assert response.json()["detail"] == "Only a project owner or admin can search users"
        directory.search_users.assert_not_awaited()

    def test_demo_project_is_refused(
        self, search_as: Callable[..., tuple[TestClient, AsyncMock]]
    ) -> None:
        client, directory = search_as("owner-id", project=_project(is_demo=True))
        response = client.get(
            "/api/v1/users/search", params={"q": "alice", "project_id": PROJECT_ID}
        )
        assert response.status_code == 403
        directory.search_users.assert_not_awaited()

    def test_project_id_is_required(
        self, search_as: Callable[..., tuple[TestClient, AsyncMock]]
    ) -> None:
        client, directory = search_as("owner-id")
        response = client.get("/api/v1/users/search", params={"q": "alice"})
        assert response.status_code == 422
        directory.search_users.assert_not_awaited()

    def test_results_are_capped(
        self, search_as: Callable[..., tuple[TestClient, AsyncMock]]
    ) -> None:
        client, directory = search_as("owner-id")
        params = {"q": "alice", "project_id": PROJECT_ID, "limit": 21}
        assert client.get("/api/v1/users/search", params=params).status_code == 422
        directory.search_users.return_value = ([SEARCH_HIT, {**SEARCH_HIT, "id": "u2"}], 2)
        params["limit"] = 1
        response = client.get("/api/v1/users/search", params=params)
        assert [item["id"] for item in response.json()["items"]] == ["u1"]

    @pytest.mark.parametrize("q", ["a", "x" * 101])
    def test_query_length_is_bounded(
        self, search_as: Callable[..., tuple[TestClient, AsyncMock]], q: str
    ) -> None:
        client, directory = search_as("owner-id")
        response = client.get("/api/v1/users/search", params={"q": q, "project_id": PROJECT_ID})
        assert response.status_code == 422
        directory.search_users.assert_not_awaited()

    def test_search_users_refuses_auth_disabled_identity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AUTH_MODE=disabled hands every signed-out caller one shared identity;
        it must not look up other accounts' names and emails."""
        monkeypatch.setattr("ontokit.core.auth.settings.auth_mode", "disabled")
        mock_user_svc = AsyncMock(spec=UserService)
        app.dependency_overrides[get_user_service] = lambda: mock_user_svc
        try:
            response = TestClient(app).get(
                "/api/v1/users/search", params={"q": "alice", "project_id": PROJECT_ID}
            )
        finally:
            app.dependency_overrides.pop(get_user_service, None)
        assert response.status_code == 403
        mock_user_svc.search_users.assert_not_awaited()

    def test_search_users_refuses_signed_out_caller(self) -> None:
        """No bearer token in an authenticated mode is a 401."""
        response = TestClient(app).get(
            "/api/v1/users/search", params={"q": "alice", "project_id": PROJECT_ID}
        )
        assert response.status_code == 401


# Scripts the commit-identity preference query itself (see tests/unit/conftest.py).
@pytest.mark.real_commit_preference
class TestCommitIdentityEndpoints:
    """Commit-authoring identity (R14, R15).

    The contributor-facing half of U9: read the alias that will appear in
    public git history, and opt in to a verified address instead.
    """

    def test_get_returns_the_alias_by_default(
        self, authed_client: tuple[TestClient, AsyncMock]
    ) -> None:
        client, session = authed_client
        result = MagicMock()
        result.scalar_one_or_none.return_value = None
        session.execute = AsyncMock(return_value=result)

        body = client.get("/api/v1/users/me/commit-identity").json()
        assert body["noreply_alias"].endswith("@users.noreply.ontokit.local")
        assert body["effective_email"] == body["noreply_alias"]
        assert body["use_verified_email"] is False
        assert "test@example.com" not in body["effective_email"]

    def test_get_returns_the_opted_in_verified_address(
        self, authed_client: tuple[TestClient, AsyncMock]
    ) -> None:
        client, session = authed_client
        preference = MagicMock()
        preference.commit_email = "1234+t@users.noreply.github.com"
        preference.commit_email_verified = True
        preference.use_verified_email = True
        result = MagicMock()
        result.scalar_one_or_none.return_value = preference
        session.execute = AsyncMock(return_value=result)

        body = client.get("/api/v1/users/me/commit-identity").json()
        assert body["effective_email"] == "1234+t@users.noreply.github.com"

    def test_unverified_address_is_not_used(
        self, authed_client: tuple[TestClient, AsyncMock]
    ) -> None:
        client, session = authed_client
        preference = MagicMock()
        preference.commit_email = "unverified@example.com"
        preference.commit_email_verified = False
        preference.use_verified_email = True
        result = MagicMock()
        result.scalar_one_or_none.return_value = preference
        session.execute = AsyncMock(return_value=result)

        body = client.get("/api/v1/users/me/commit-identity").json()
        assert body["effective_email"] != "unverified@example.com"
        assert body["commit_email_verified"] is False

    def test_patch_updates_the_preference(
        self, authed_client: tuple[TestClient, AsyncMock]
    ) -> None:
        client, session = authed_client
        preference = MagicMock()
        preference.commit_email = None
        preference.commit_email_verified = False
        preference.use_verified_email = False
        result = MagicMock()
        result.scalar_one_or_none.return_value = preference
        session.execute = AsyncMock(return_value=result)

        response = client.patch(
            "/api/v1/users/me/commit-identity",
            json={"commit_email": "1234+t@users.noreply.github.com"},
        )
        assert response.status_code == 200
        assert preference.commit_email == "1234+t@users.noreply.github.com"
        assert preference.commit_email_verified is False

    def test_patch_explicit_null_clears_email_verification_and_opt_in(
        self, authed_client: tuple[TestClient, AsyncMock]
    ) -> None:
        client, session = authed_client
        preference = MagicMock()
        preference.commit_email = "1234+t@users.noreply.github.com"
        preference.commit_email_verified = True
        preference.use_verified_email = True
        result = MagicMock()
        result.scalar_one_or_none.return_value = preference
        session.execute = AsyncMock(return_value=result)

        response = client.patch("/api/v1/users/me/commit-identity", json={"commit_email": None})

        assert response.status_code == 200
        assert preference.commit_email is None
        assert preference.commit_email_verified is False
        assert preference.use_verified_email is False

    def test_patch_omitted_email_preserves_address(
        self, authed_client: tuple[TestClient, AsyncMock]
    ) -> None:
        client, session = authed_client
        preference = MagicMock()
        preference.commit_email = "1234+t@users.noreply.github.com"
        preference.commit_email_verified = True
        preference.use_verified_email = True
        result = MagicMock()
        result.scalar_one_or_none.return_value = preference
        session.execute = AsyncMock(return_value=result)

        response = client.patch(
            "/api/v1/users/me/commit-identity", json={"use_verified_email": False}
        )

        assert response.status_code == 200
        assert preference.commit_email == "1234+t@users.noreply.github.com"
        assert preference.commit_email_verified is True
        assert preference.use_verified_email is False
