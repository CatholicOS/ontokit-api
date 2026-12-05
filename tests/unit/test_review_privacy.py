# ruff: noqa: F811  (compare fixtures are imported and requested by name)
"""Signed-out and non-member readers never receive reviewer comments or identity.

Owner decision, 2026-12-04: "hide comments and user IDs from signed-out readers;
they still see the changes and whether each was accepted or rejected."
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from ontokit.core.auth import CurrentUser, get_current_user_optional
from ontokit.main import app
from ontokit.schemas.analytics import (
    ChangeAuthor,
    ChangeAuthorCount,
    ChangedEntitiesResponse,
    ChangedEntity,
    ChangeEvent,
    ChangesSummary,
    ChangesWindow,
    ProjectChangeItem,
    ProjectChangesResponse,
)
from ontokit.schemas.compare import CompareDecisionMark, CompareEntity, CompareItem, StoredDecision
from ontokit.services.compare_service import compare_cache
from ontokit.services.review_privacy import (
    can_see_reviewer_identity,
    redact_changes,
    redact_compare_item,
    redact_stored_decision,
)
from tests.unit.test_compare_decisions import (  # noqa: F401  (fixtures)
    COMPARE,
    DECISIONS,
    PROJECT_ID,
    _item,
    _listing,
    _target,
    git,
    project,
    store,
)

REVIEWER = "reviewer-subject-1"
SECRET = "Rejected because of the Johnson matter"
ANALYTICS = f"/api/v1/projects/{PROJECT_ID}/analytics"

EDITOR = CurrentUser(id=REVIEWER, name="Reviewer", roles=[])
STRANGER = CurrentUser(id="stranger-1", name="Stranger", roles=[])
ROOT = CurrentUser(id="root-1", name="Root", roles=[])


def _as(user: CurrentUser | None) -> None:
    async def override() -> CurrentUser | None:
        return user

    app.dependency_overrides[get_current_user_optional] = override


def _role(project: MagicMock, role: str | None) -> None:
    project.user_role = role


# ---- the seam -------------------------------------------------------------


def _mark() -> CompareDecisionMark:
    return CompareDecisionMark(
        decision="rejected", comment=SECRET, user_id=REVIEWER, updated_at="2026-12-04T00:00:00"
    )


def test_seam_redacts_marks_without_mutating_the_input() -> None:
    item = CompareItem(
        change_id="ab",
        entity=CompareEntity(iri="http://e/x", label="X"),
        change_type="label_added",
        property="p",
        decision=_mark(),
    )
    shaped = redact_compare_item(item)
    assert shaped.decision is not None
    assert (shaped.decision.comment, shaped.decision.user_id) == (None, None)
    assert shaped.decision.decision == "rejected"
    assert shaped.decision.state == "current"
    assert item.decision is not None and item.decision.comment == SECRET
    assert redact_compare_item(item.model_copy(update={"decision": None})).decision is None


def test_seam_redacts_stored_decisions() -> None:
    stored = StoredDecision(
        change_id="ab",
        decision="accepted",
        comment=SECRET,
        user_id=REVIEWER,
        base_sha="a",
        head_sha="b",
        orphaned=False,
    )
    shaped = redact_stored_decision(stored)
    assert (shaped.comment, shaped.user_id, shaped.decision) == (None, None, "accepted")
    assert stored.user_id == REVIEWER


@pytest.mark.parametrize(
    ("user", "role", "expected"),
    [
        (None, "owner", False),
        (CurrentUser(id="anonymous", roles=[], is_anonymous=True), "viewer", False),
        (STRANGER, None, False),
        (EDITOR, "viewer", True),
        (EDITOR, "editor", True),
    ],
)
def test_audience_rule(user: CurrentUser | None, role: str | None, expected: bool) -> None:
    assert can_see_reviewer_identity(MagicMock(user_role=role), user) is expected


def test_superadmin_sees_identity() -> None:
    with patch("ontokit.core.auth.settings") as settings:
        settings.superadmin_ids = [ROOT.id]
        assert can_see_reviewer_identity(MagicMock(user_role=None), ROOT) is True


def _changes() -> ProjectChangesResponse:
    event = ChangeEvent(
        id="1",
        project_id=str(PROJECT_ID),
        branch="main",
        entity_iri="http://e/x",
        entity_type="class",
        event_type="update",
        user_id=REVIEWER,
        user_name="Reviewer Name",
        created_at="2026-12-04T00:00:00",
    )
    return ProjectChangesResponse(
        window=ChangesWindow(days=7, since="a", until="b", branch="main"),
        summary=ChangesSummary(
            total_events=1,
            entities_changed=1,
            by_net_change={"modified": 1},
            by_origin={},
            authors=[ChangeAuthorCount(user_id=REVIEWER, user_name="Reviewer Name", event_count=1)],
        ),
        items=[
            ProjectChangeItem(
                entity_iri="http://e/x",
                net_change="modified",
                origins=[],
                last_changed_at="2026-12-04T00:00:00",
                entity_type="class",
                label="X",
                event_count=1,
                authors=[ChangeAuthor(user_id=REVIEWER, user_name="Reviewer Name")],
                field_changes=[],
                events=[event],
            )
        ],
        next_cursor=None,
    )


def test_seam_redacts_change_feed_without_mutating_the_input() -> None:
    original = _changes()
    shaped = redact_changes(original)
    assert shaped.summary.authors == [] and shaped.items[0].authors == []
    event = shaped.items[0].events[0]
    assert (event.user_id, event.user_name) == (None, None)
    assert event.event_type == "update" and shaped.items[0].event_count == 1
    assert original.items[0].events[0].user_id == REVIEWER


# ---- compare, next, decisions --------------------------------------------


@pytest.fixture(autouse=True)
def _reset_audience() -> Iterator[None]:
    yield
    compare_cache.clear()


def _decide(client: TestClient) -> tuple[str, dict[str, Any]]:
    listing = _listing(client)
    change = _item(listing, "es")["change_id"]
    body = {
        **_target(listing),
        "decisions": [{"change_id": change, "decision": "rejected", "comment": SECRET}],
    }
    assert client.put(DECISIONS, json=body).status_code == 200
    compare_cache.clear()
    return change, listing


def _assert_clean(text: str) -> None:
    assert SECRET not in text
    assert REVIEWER not in text
    assert "test-user-id" not in text


@pytest.mark.usefixtures("git", "store")
class TestCompareAudiences:
    def test_listing_and_decisions_by_audience(
        self, authed_client: tuple[TestClient, AsyncMock], project: MagicMock
    ) -> None:
        client, _ = authed_client
        change, _listing_body = _decide(client)
        params = {"base": "main", "head": "draft"}

        def listing() -> dict[str, Any]:
            return _listing(client)

        def mark_of(body: dict[str, Any]) -> dict[str, Any]:
            return next(i for i in body["items"] if i["change_id"] == change)["decision"]

        # Editor populates the cache with the unredacted rows first.
        _as(EDITOR)
        full = mark_of(listing())
        assert full["comment"] == SECRET and full["user_id"] == "test-user-id"
        assert (
            next(i for i in client.get(DECISIONS, params=params).json()["items"])["comment"]
            == SECRET
        )

        for user, role in ((None, None), (STRANGER, None)):
            _as(user)
            _role(project, role)
            body = listing()
            redacted = mark_of(body)
            assert redacted["decision"] == "rejected" and redacted["state"] == "current"
            assert redacted["comment"] is None and redacted["user_id"] is None
            assert "comment" in redacted and "user_id" in redacted
            _assert_clean(client.get(COMPARE, params=params).text)
            stored = client.get(DECISIONS, params=params)
            _assert_clean(stored.text)
            row = stored.json()["items"][0]
            assert row["decision"] == "rejected"
            assert row["comment"] is None and row["user_id"] is None

        # A cached body from the anonymous request must not downgrade members.
        _as(EDITOR)
        _role(project, "viewer")
        assert mark_of(listing())["comment"] == SECRET
        assert client.get(DECISIONS, params=params).json()["items"][0]["user_id"] == "test-user-id"

    def test_next_and_tree_by_audience(
        self, authed_client: tuple[TestClient, AsyncMock], project: MagicMock
    ) -> None:
        client, _ = authed_client
        change, _listing_body = _decide(client)
        params = {"base": "main", "head": "draft", "decision": "rejected"}
        url = f"{COMPARE}/next"

        _as(EDITOR)
        _role(project, "viewer")
        found = client.get(url, params=params).json()["change"]
        assert found["change_id"] == change
        assert found["decision"]["comment"] == SECRET

        _as(None)
        for path in ("next", "tree", "locate"):
            extra = {"entity": "http://example.org/onto#Contract"} if path == "locate" else {}
            response = client.get(f"{COMPARE}/{path}", params={**params, **extra})
            assert response.status_code == 200, response.text
            _assert_clean(response.text)
        found = client.get(url, params=params).json()["change"]
        assert found["change_id"] == change
        assert found["decision"]["decision"] == "rejected"
        assert found["decision"]["comment"] is None and found["decision"]["user_id"] is None

        _as(EDITOR)
        assert client.get(url, params=params).json()["change"]["decision"]["comment"] == SECRET


# ---- analytics ------------------------------------------------------------


@pytest.fixture
def analytics(
    authed_client: tuple[TestClient, AsyncMock],
) -> Iterator[tuple[TestClient, MagicMock]]:
    client, _ = authed_client
    project = MagicMock(user_role="viewer")
    service = MagicMock()
    service.get = AsyncMock(return_value=project)
    events = MagicMock()
    events.list_changes = AsyncMock(side_effect=lambda *_a, **_k: _changes())
    events.list_changed_entities = AsyncMock(
        return_value=ChangedEntitiesResponse(
            items=[
                ChangedEntity(
                    entity_iri="http://e/x",
                    net_change="modified",
                    origins=[],
                    last_changed_at="2026-12-04T00:00:00",
                )
            ],
            truncated=False,
        )
    )
    with (
        patch("ontokit.api.routes.analytics.get_project_service", return_value=service),
        patch("ontokit.api.routes.analytics.ChangeEventService", return_value=events),
        patch("ontokit.api.routes.analytics._resolve_branch", AsyncMock(return_value="main")),
        patch("ontokit.api.routes.analytics._begin_snapshot", AsyncMock()),
    ):
        yield client, project


class TestAnalyticsAudiences:
    @pytest.mark.parametrize(
        ("user", "role", "sees"),
        [
            (None, None, False),
            (STRANGER, None, False),
            (EDITOR, "viewer", True),
            (EDITOR, "editor", True),
        ],
    )
    def test_changes(
        self,
        analytics: tuple[TestClient, MagicMock],
        user: CurrentUser | None,
        role: str | None,
        sees: bool,
    ) -> None:
        client, project = analytics
        _as(user)
        _role(project, role)
        response = client.get(f"{ANALYTICS}/changes")
        assert response.status_code == 200, response.text
        body = response.json()
        item = body["items"][0]
        event = item["events"][0]
        assert item["event_count"] == 1 and event["event_type"] == "update"
        if sees:
            assert event["user_id"] == REVIEWER and event["user_name"] == "Reviewer Name"
            assert item["authors"][0]["user_id"] == REVIEWER
            assert body["summary"]["authors"][0]["event_count"] == 1
        else:
            assert "user_id" in event and event["user_id"] is None and event["user_name"] is None
            assert item["authors"] == [] and body["summary"]["authors"] == []
            assert REVIEWER not in response.text and "Reviewer Name" not in response.text

    def test_author_filter_needs_membership(self, analytics: tuple[TestClient, MagicMock]) -> None:
        client, project = analytics
        _as(None)
        assert client.get(f"{ANALYTICS}/changes", params={"author": REVIEWER}).status_code == 403
        _as(EDITOR)
        _role(project, "viewer")
        assert client.get(f"{ANALYTICS}/changes", params={"author": REVIEWER}).status_code == 200

    def test_changed_entities_carries_no_identity(
        self, analytics: tuple[TestClient, MagicMock]
    ) -> None:
        client, _ = analytics
        _as(None)
        response = client.get(f"{ANALYTICS}/changed-entities")
        assert response.status_code == 200
        assert set(response.json()["items"][0]) == {
            "entity_iri",
            "net_change",
            "origins",
            "last_changed_at",
        }
