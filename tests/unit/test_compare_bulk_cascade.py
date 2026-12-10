"""Locked bulk orphan cascade tests with synthetic compare items."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from fastapi import HTTPException

from ontokit.api.routes import compare
from ontokit.schemas.compare import (
    BulkDecisionRequest,
    DecisionPreviewRequest,
    DecisionPreviewResponse,
    DecisionSetResponse,
)
from ontokit.services.compare_decision_service import DecisionInput
from ontokit.services.compare_service import CompareItem, DecisionMark, compare_graphs
from tests.unit.test_compare_hierarchy import NS, graph

PROJECT_ID = UUID(int=1)
PARENT_FILTER = {"entity": [NS + "Parent"], "change_type": ["entity_added"]}
REQUEST = {
    "base": "main",
    "head": "draft",
    "base_sha": "a" * 40,
    "head_sha": "b" * 40,
    "filters": PARENT_FILTER,
    "decision": "rejected",
    "orphan_policy": "reject_descendants",
}


@pytest.fixture
def review(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[compare._Comparison, AsyncMock, AsyncMock]:
    base = graph(":Root a owl:Class . :Moved a owl:Class ; rdfs:subClassOf :Old .")
    move_target = getattr(request, "param", "Root")
    head = graph(f"""
        :Root a owl:Class .
        :Parent a owl:Class ; rdfs:subClassOf :Root .
        :Child a owl:Class ; rdfs:subClassOf :Parent .
        :Moved a owl:Class ; rdfs:subClassOf :{move_target} .
    """)
    diff = compare_graphs(base, head)
    for item in diff.items:
        if item.entity.iri == NS + "Child" or (
            item.entity.iri == NS + "Moved" and item.change_type == "parent_added"
        ):
            item.decision = DecisionMark("accepted")
    comparison = compare._Comparison("a" * 40, "b" * 40, diff.items, hierarchy=diff.hierarchy)
    target = AsyncMock(return_value=comparison)
    locked = False

    @asynccontextmanager
    async def locks(_db: object, project_id: UUID, refs: set[str]) -> AsyncIterator[None]:
        nonlocal locked
        assert (project_id, refs) == (PROJECT_ID, {"main", "draft"})
        locked = True
        try:
            yield
        finally:
            locked = False

    async def load_marks(*_args: object) -> list[CompareItem]:
        assert locked == isinstance(target.call_args.args[-1], BulkDecisionRequest)
        return comparison.items

    async def upsert(*, inputs: list[DecisionInput], **_kwargs: object) -> int:
        assert locked
        return len(inputs)

    db = AsyncMock()
    writer = AsyncMock(side_effect=upsert)
    monkeypatch.setattr(compare, "branch_write_locks", locks)
    monkeypatch.setattr(compare, "_decision_target", target)
    monkeypatch.setattr(compare, "_require_current_refs", AsyncMock())
    monkeypatch.setattr(compare, "_marked_items", load_marks)
    monkeypatch.setattr(compare.CompareDecisionService, "upsert", writer)
    return comparison, db, writer


async def write(db: AsyncMock, **changes: object) -> DecisionSetResponse:
    request = BulkDecisionRequest.model_validate({**REQUEST, **changes})
    return await compare.set_decisions_by_filter(PROJECT_ID, request, db, Mock(), Mock())


async def preview(db: AsyncMock, **changes: object) -> DecisionPreviewResponse:
    request = DecisionPreviewRequest.model_validate({**REQUEST, **changes})
    return await compare.preview_decisions(PROJECT_ID, request, db, Mock(), Mock())


async def test_undecided_bulk_scope_can_confirm_accepted_cascade(
    review: tuple[compare._Comparison, AsyncMock, AsyncMock],
) -> None:
    comparison, db, writer = review

    with pytest.raises(HTTPException) as conflict:
        await write(db)

    assert conflict.value.status_code == 409
    assert conflict.value.detail == {
        "code": "count_mismatch",
        "will_overwrite": 1,
        "cascade": {"changes": 1, "will_overwrite": {"accepted": 1, "rejected": 0}},
    }
    writer.assert_not_awaited()
    db.commit.assert_not_awaited()

    proposed = await preview(db, overwrite=True)

    assert (proposed.will_change, proposed.will_overwrite) == (3, 1)
    assert proposed.cascade is not None
    assert proposed.cascade.model_dump() == conflict.value.detail["cascade"]
    writer.assert_not_awaited()
    db.commit.assert_not_awaited()

    confirmed = await write(db, overwrite=True)

    assert confirmed.model_dump(exclude_unset=True) == {"updated": 4, "closure_applied": 3}
    writer.assert_awaited_once()
    assert {entry.change_id: entry.decision for entry in writer.call_args.kwargs["inputs"]} == {
        item.change_id: "rejected"
        for item in comparison.items
        if item.entity.iri in {NS + "Parent", NS + "Child"}
    }
    db.commit.assert_awaited_once()


@pytest.mark.parametrize("orphan_policy", [None, "reject_descendants"])
async def test_bare_bulk_overwrite_requires_a_cascade_that_overturns_acceptances(
    review: tuple[compare._Comparison, AsyncMock, AsyncMock], orphan_policy: str | None
) -> None:
    comparison, db, writer = review
    if orphan_policy:
        for item in comparison.items:
            item.decision = None

    with pytest.raises(HTTPException) as invalid:
        await write(db, overwrite=True, orphan_policy=orphan_policy)

    assert invalid.value.status_code == 422
    writer.assert_not_awaited()
    db.commit.assert_not_awaited()


async def test_direct_overwrite_still_requires_the_exact_count(
    review: tuple[compare._Comparison, AsyncMock, AsyncMock],
) -> None:
    comparison, db, writer = review
    for item in comparison.items:
        item.decision = DecisionMark("accepted")

    with pytest.raises(HTTPException) as conflict:
        await write(
            db,
            filters={**PARENT_FILTER, "decision": ["accepted"]},
            overwrite=True,
            expected_count=1,
        )

    assert conflict.value.status_code == 409
    assert conflict.value.detail == {"code": "count_mismatch", "will_overwrite": 3}
    writer.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.parametrize("review", ["Child"], indirect=True)
async def test_cascade_itself_cannot_overwrite_a_decided_move_partner(
    review: tuple[compare._Comparison, AsyncMock, AsyncMock],
) -> None:
    _, db, writer = review

    with pytest.raises(HTTPException) as conflict:
        await write(db, overwrite=True)

    assert conflict.value.status_code == 409
    assert conflict.value.detail == {"code": "count_mismatch", "will_overwrite": 2}
    writer.assert_not_awaited()
    db.commit.assert_not_awaited()

    confirmed = await write(
        db,
        filters={**PARENT_FILTER, "decision": ["undecided", "accepted"]},
        overwrite=True,
        expected_count=2,
    )
    assert confirmed.model_dump(exclude_unset=True) == {"updated": 6, "closure_applied": 5}


@pytest.mark.parametrize("review", ["Child"], indirect=True)
async def test_bulk_cascade_rechecks_move_acceptance_since_preview(
    review: tuple[compare._Comparison, AsyncMock, AsyncMock],
) -> None:
    comparison, db, writer = review
    move = [item for item in comparison.items if item.entity.iri == NS + "Moved"]
    assert {item.change_type for item in move} == {"parent_removed", "parent_added"}
    for item in move:
        item.decision = None

    filters = {**PARENT_FILTER, "decision": ["undecided", "accepted"]}
    proposed = await preview(db, filters=filters, overwrite=True)
    assert proposed.will_overwrite == 1
    assert proposed.cascade is not None
    assert proposed.cascade.will_overwrite.accepted == 1

    # Another reviewer accepts the move on the same compared refs.
    for item in move:
        item.decision = DecisionMark("accepted")

    with pytest.raises(HTTPException) as conflict:
        await write(db, filters=filters, overwrite=True, expected_count=proposed.will_overwrite)

    assert conflict.value.status_code == 409
    assert conflict.value.detail == {"code": "count_mismatch", "will_overwrite": 3}
    writer.assert_not_awaited()
    db.commit.assert_not_awaited()

    refreshed = await preview(db, filters=filters, overwrite=True)
    assert refreshed.will_overwrite == 3
    assert refreshed.cascade is not None
    assert refreshed.cascade.will_overwrite.accepted == 3
    confirmed = await write(db, filters=filters, overwrite=True, expected_count=3)
    assert confirmed.model_dump(exclude_unset=True) == {"updated": 6, "closure_applied": 5}
    writer.assert_awaited_once()
    written = {entry.change_id: entry.decision for entry in writer.call_args.kwargs["inputs"]}
    assert all(written[item.change_id] == "rejected" for item in move)
    db.commit.assert_awaited_once()


async def test_cascade_confirmation_does_not_authorize_a_decided_direct_move_partner(
    review: tuple[compare._Comparison, AsyncMock, AsyncMock],
) -> None:
    _, db, writer = review

    with pytest.raises(HTTPException) as conflict:
        await write(
            db,
            filters={
                "entity": [NS + "Parent", NS + "Moved"],
                "change_type": ["entity_added", "parent_removed"],
            },
            overwrite=True,
            expected_count=2,
        )

    assert conflict.value.status_code == 409
    assert conflict.value.detail == {"code": "count_mismatch", "will_overwrite": 2}
    writer.assert_not_awaited()
    db.commit.assert_not_awaited()
