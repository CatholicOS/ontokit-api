"""Tests for sitemap notifier (ontokit/services/sitemap_notifier.py)."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from ontokit.services import sitemap_notifier

PROJECT_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")
FRONTEND_URL = "https://frontend.example.test"
SITEMAP_URL = "https://frontend.example.test/api/sitemap"


@pytest.fixture
def sitemap_settings(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    settings = SimpleNamespace(frontend_url=FRONTEND_URL, revalidation_secret="test-secret")
    monkeypatch.setattr(sitemap_notifier, "settings", settings)
    return settings


@pytest.fixture
def mock_http_client(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    client = AsyncMock()
    client.post.return_value = httpx.Response(200)
    client.__aenter__.return_value = client
    monkeypatch.setattr(sitemap_notifier.httpx, "AsyncClient", Mock(return_value=client))
    return client


class TestNotifySitemapAdd:
    @pytest.mark.asyncio
    async def test_does_nothing_when_not_configured(
        self, sitemap_settings: SimpleNamespace
    ) -> None:
        sitemap_settings.frontend_url = ""
        with patch.object(sitemap_notifier.httpx, "AsyncClient") as mock_cls:
            await sitemap_notifier.notify_sitemap_add(PROJECT_ID)
            mock_cls.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("suffix", ["", "/"], ids=["no-slash", "trailing-slash"])
    async def test_posts_add_payload(
        self, mock_http_client: AsyncMock, sitemap_settings: SimpleNamespace, suffix: str
    ) -> None:
        sitemap_settings.frontend_url = FRONTEND_URL + suffix

        await sitemap_notifier.notify_sitemap_add(PROJECT_ID)

        mock_http_client.post.assert_awaited_once_with(
            SITEMAP_URL,
            json={"secret": "test-secret", "action": "add", "url": f"/projects/{PROJECT_ID}"},
        )

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("sitemap_settings")
    async def test_includes_lastmod_when_provided(self, mock_http_client: AsyncMock) -> None:
        lastmod = datetime(2025, 6, 15, 12, 0, 0, tzinfo=UTC)

        await sitemap_notifier.notify_sitemap_add(PROJECT_ID, lastmod=lastmod)

        assert mock_http_client.post.call_args.kwargs["json"]["lastmod"] == lastmod.isoformat()

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("sitemap_settings")
    async def test_http_error_is_logged_without_raising(
        self, mock_http_client: AsyncMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_http_client.post.return_value = httpx.Response(503, text="Unavailable")

        await sitemap_notifier.notify_sitemap_add(PROJECT_ID)

        assert (
            sitemap_notifier.__name__,
            logging.WARNING,
            "Sitemap revalidation failed: 503 Unavailable",
        ) in caplog.record_tuples


class TestNotifySitemapRemove:
    @pytest.mark.asyncio
    async def test_does_nothing_when_not_configured(
        self, sitemap_settings: SimpleNamespace
    ) -> None:
        sitemap_settings.revalidation_secret = ""
        with patch.object(sitemap_notifier.httpx, "AsyncClient") as mock_cls:
            await sitemap_notifier.notify_sitemap_remove(PROJECT_ID)
            mock_cls.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("suffix", ["", "/"], ids=["no-slash", "trailing-slash"])
    async def test_posts_remove_payload(
        self, mock_http_client: AsyncMock, sitemap_settings: SimpleNamespace, suffix: str
    ) -> None:
        sitemap_settings.frontend_url = FRONTEND_URL + suffix

        await sitemap_notifier.notify_sitemap_remove(PROJECT_ID)

        mock_http_client.post.assert_awaited_once_with(
            SITEMAP_URL,
            json={"secret": "test-secret", "action": "remove", "url": f"/projects/{PROJECT_ID}"},
        )

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("sitemap_settings")
    async def test_transport_error_is_logged_without_raising(
        self, mock_http_client: AsyncMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_http_client.post.side_effect = httpx.ConnectError("Connection refused")

        await sitemap_notifier.notify_sitemap_remove(PROJECT_ID)

        assert (
            sitemap_notifier.__name__,
            logging.WARNING,
            f"Sitemap revalidation request to {SITEMAP_URL} failed",
        ) in caplog.record_tuples
