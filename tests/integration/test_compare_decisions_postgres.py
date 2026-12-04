"""Compare decisions on PostgreSQL: chunked upserts, JSON edits, and overwrite."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.models.compare_decision import CompareDecision
from ontokit.models.project import Project
from ontokit.services.compare_decision_service import CompareDecisionService, DecisionInput
from ontokit.services.compare_service import ChangeValue, CompareEntity, CompareItem
from tests.integration.conftest import needs_db

pytestmark = [pytest.mark.integration, needs_db]


def _items(count: int) -> list[CompareItem]:
    return [
        CompareItem(
            change_id=f"{n:032x}",
            entity=CompareEntity(f"http://example.org/onto#C{n}", "class", f"C{n}"),
            change_type="label_added",
            property="http://www.w3.org/2000/01/rdf-schema#label",
            language="es",
            before=None,
            after=ChangeValue("literal", f"Clase {n}", "es"),
        )
        for n in range(count)
    ]


@pytest.mark.asyncio
async def test_twenty_five_hundred_marks_upsert_in_chunks(real_db_session: AsyncSession) -> None:
    project_id = uuid4()
    real_db_session.add(Project(id=project_id, name="Decisions", owner_id="test"))
    await real_db_session.flush()
    items = _items(2_500)
    service = CompareDecisionService(real_db_session)

    async def mark(decision: str, edit: str | None = None) -> int:
        return await service.upsert(
            project_id=project_id,
            base_ref="main",
            head_ref="draft/es",
            base_sha="a" * 40,
            head_sha="b" * 40,
            items=items,
            inputs=[DecisionInput(i.change_id, decision, edit) for i in items],
            user_id="reviewer",
        )

    assert await mark("rejected") == 2_500
    assert await mark("accepted", "Clase revisada") == 2_500

    count = await real_db_session.scalar(
        select(func.count())
        .select_from(CompareDecision)
        .where(CompareDecision.project_id == project_id)
    )
    assert count == 2_500
    marks = await service.load(project_id, "main", "draft/es")
    assert {m.decision for m in marks} == {"accepted"}
    merged = CompareDecisionService.apply(items, marks, "a" * 40, "b" * 40)
    assert merged[0].decision is not None
    assert merged[0].decision.edited_value == ChangeValue("literal", "Clase revisada", "es", None)
    assert merged[0].decision.state == "current"
    assert all(m.dependency_fingerprint == {} for m in marks)
    replacement = _items(2_501)[-1]
    await service.supersede(
        project_id, "main", "draft/es", items[0].change_id, replacement.change_id
    )
    page = await service.apply_states([replacement, *items[1:]], project_id, "main", "draft/es")
    assert page[0].decision is None
    assert page[0].supersedes is not None
    assert page[0].supersedes.change_id == items[0].change_id
    assert page[1].decision is not None and page[1].decision.state == "current"
