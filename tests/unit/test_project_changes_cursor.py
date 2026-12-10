"""Check the query and snapshot contract of changes-feed cursors."""

from __future__ import annotations

from base64 import urlsafe_b64encode
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from ontokit.models.change_event import EntityChangeEvent
from ontokit.services.change_event_service import ChangeEventService, InvalidChangesCursor

PROJECT = UUID(int=1)
OTHER_PROJECT = UUID(int=2)
BASE_IRI = "https://example.org/ontology#"
TABLE = sa.inspect(EntityChangeEvent).local_table


@pytest.fixture
def feed() -> Iterator[tuple[ChangeEventService, Connection]]:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Session(bind=connection) as session:
        TABLE.create(connection)
        db = AsyncMock()
        db.execute.side_effect = session.execute
        yield ChangeEventService(db), connection
    engine.dispose()


def _row(number: int, recorded_xact: int | None) -> dict[str, object]:
    return {
        "id": UUID(int=number),
        "project_id": PROJECT,
        "branch": "trunk",
        "entity_iri": f"{BASE_IRI}E{number:02d}",
        "entity_type": "class",
        "event_type": "update",
        "user_id": "user-a",
        "origin": "human",
        "changed_fields": [],
        "created_at": datetime.now(UTC) - timedelta(hours=number),
        "recorded_xact": recorded_xact,
    }


def _encode(*fields: str) -> str:
    return urlsafe_b64encode("|".join(fields).encode()).decode()


@pytest.mark.asyncio
async def test_later_pages_keep_only_events_their_snapshot_saw(feed) -> None:
    service, connection = feed
    # Recorded before the column existed, before the horizon, running, after it.
    xacts = [None, 5, 13, 12, 15, 20, 25]
    connection.execute(TABLE.insert(), [_row(n, x) for n, x in enumerate(xacts, 1)])
    until = datetime.now(UTC).isoformat()
    # A cursor ahead of every entity, so the page holds whatever the snapshot saw.
    cursor = _encode(until, until, "10:10:2,5", BASE_IRI)

    page = await service.list_changes(PROJECT, branch="trunk", cursor=cursor)

    assert [item.entity_iri.removeprefix(BASE_IRI) for item in page.items] == [
        "E01",
        "E02",
        "E03",
    ]
    assert page.summary.total_events == 3
    assert page.window.until == until


@pytest.mark.asyncio
async def test_legacy_cursor_issues_a_bound_continuation(feed) -> None:
    service, connection = feed
    connection.execute(TABLE.insert(), [_row(n, None) for n in range(1, 4)])
    until = datetime.now(UTC).isoformat()
    cursor = _encode(until, until, "1000:10:3,7", BASE_IRI)

    page = await service.list_changes(PROJECT, branch="trunk", limit=1, cursor=cursor)

    assert page.next_cursor is not None
    resumed = await service.list_changes(
        PROJECT, branch="trunk", origin=[], author=[], cursor=page.next_cursor
    )
    assert [item.entity_iri for item in resumed.items] == [BASE_IRI + "E02", BASE_IRI + "E03"]
    assert resumed.window.until == until
    assert resumed.summary == page.summary
    with pytest.raises(InvalidChangesCursor):
        await service.list_changes(PROJECT, branch="trunk", days=8, cursor=page.next_cursor)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("project_id", OTHER_PROJECT),
        ("branch", "feature"),
        ("days", 8),
        ("origin", ["ai"]),
        ("author", ["user-b"]),
        ("entity_type", ["property"]),
        ("event_type", ["create"]),
    ],
)
@pytest.mark.asyncio
async def test_first_page_cursor_rejects_a_changed_query(feed, field, value) -> None:
    service, connection = feed
    connection.execute(
        TABLE.insert(),
        [
            _row(1, None),
            _row(2, None),
            _row(3, None) | {"project_id": OTHER_PROJECT},
            _row(4, None) | {"branch": "feature"},
        ],
    )
    query = {
        "project_id": PROJECT,
        "branch": "trunk",
        "days": 7,
        "origin": ["human"],
        "author": ["user-a"],
        "entity_type": ["class"],
        "event_type": ["update"],
    }
    first = await service.list_changes(**query, limit=1)

    assert [item.entity_iri for item in first.items] == [BASE_IRI + "E01"]
    assert first.next_cursor is not None
    with pytest.raises(InvalidChangesCursor):
        await service.list_changes(**(query | {field: value}), cursor=first.next_cursor)


@pytest.mark.asyncio
async def test_equivalent_filters_walk_the_first_pages_snapshot(feed, monkeypatch) -> None:
    service, connection = feed
    current_snapshot = "10:20:12,15"
    monkeypatch.setattr(
        "ontokit.services.change_event_service._current_snapshot",
        lambda: sa.literal(current_snapshot),
    )
    connection.execute(TABLE.insert(), [_row(n, 13) for n in range(1, 5)])
    filters = {
        "origin": ["human", "ai"],
        "author": ["user-a", "user-b"],
        "entity_type": ["class", "property"],
        "event_type": ["update", "create"],
    }
    first = await service.list_changes(PROJECT, branch="trunk", limit=1, **filters)
    # A backdated event from a transaction that was in flight on the first page.
    connection.execute(TABLE.insert(), _row(5, 12))
    current_snapshot = "20:25:"

    equivalent_filters = {
        name: [values[1], values[0], values[1]] for name, values in filters.items()
    }
    page = first
    items = list(first.items)
    for limit in (1, 2):
        assert page.next_cursor is not None
        page = await service.list_changes(
            PROJECT, branch="trunk", cursor=page.next_cursor, limit=limit, **equivalent_filters
        )
        assert page.window == first.window
        assert page.summary == first.summary
        items.extend(page.items)

    assert [item.entity_iri for item in items] == [f"{BASE_IRI}E{n:02d}" for n in range(1, 5)]
    assert page.next_cursor is None
    fresh = await service.list_changes(PROJECT, branch="trunk", **filters)
    assert fresh.items[-1].entity_iri == BASE_IRI + "E05"
    assert fresh.summary.total_events == 5


@pytest.mark.asyncio
async def test_cursor_fits_the_http_limit_at_a_legacy_boundary(feed) -> None:
    service, connection = feed
    until = datetime.now(UTC).replace(microsecond=123456) - timedelta(minutes=1)
    timestamp = until - timedelta(hours=1)
    iri = BASE_IRI + "é" * 1483 + "|tail"
    connection.execute(
        TABLE.insert(),
        [_row(1, None) | {"entity_iri": iri, "created_at": timestamp}, _row(2, None)],
    )
    snapshot = "1:0:"
    assert len(_encode(until.isoformat(), timestamp.isoformat(), snapshot, iri)) == 4096
    cursor = _encode(until.isoformat(), until.isoformat(), snapshot, BASE_IRI)

    first = await service.list_changes(PROJECT, branch="trunk", limit=1, cursor=cursor)

    assert [item.entity_iri for item in first.items] == [iri]
    assert first.next_cursor is not None
    assert len(first.next_cursor) <= 4096
    resumed = await service.list_changes(PROJECT, branch="trunk", cursor=first.next_cursor)
    assert [item.entity_iri for item in resumed.items] == [BASE_IRI + "E02"]


@pytest.mark.parametrize(
    "snapshot",
    [
        "",
        "abc",
        "10:20",
        "0:0:",  # No transaction id is zero.
        "10:-5:",
        "10:5:5",  # A running transaction at or past the horizon.
        "10:5:1,9",
        "10:5:,",
        f"{2**63}:0:",
        "10:5:1 ",
    ],
)
@pytest.mark.asyncio
async def test_a_tampered_snapshot_is_rejected(feed, snapshot: str) -> None:
    service, _ = feed
    until = datetime.now(UTC).isoformat()

    with pytest.raises(InvalidChangesCursor):
        await service.list_changes(
            PROJECT, branch="trunk", cursor=_encode(until, until, snapshot, BASE_IRI + "E01")
        )


@pytest.mark.asyncio
async def test_a_cursor_without_a_snapshot_is_rejected(feed) -> None:
    service, _ = feed
    until = datetime.now(UTC).isoformat()

    with pytest.raises(InvalidChangesCursor):
        await service.list_changes(
            PROJECT, branch="trunk", cursor=_encode(until, until, BASE_IRI + "E01")
        )
