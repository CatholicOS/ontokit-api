"""Statement-level AI origin on PostgreSQL: the array-bind path and a large draft."""

from __future__ import annotations

import time
from uuid import uuid4

import pytest
from rdflib import Graph, Literal, Namespace
from rdflib.namespace import OWL, RDF, RDFS
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.models.project import Project
from ontokit.services.compare_service import compare_graphs
from ontokit.services.statement_origin_service import StatementOriginService
from tests.integration.conftest import needs_db

pytestmark = [pytest.mark.integration, needs_db]

EX = Namespace("http://example.org/onto#")


@pytest.mark.asyncio
async def test_twenty_thousand_recorded_labels_resolve_as_ai(
    real_db_session: AsyncSession,
) -> None:
    """20,000 subjects exceed asyncpg's 32,767-parameter limit only with IN lists."""
    project_id = uuid4()
    real_db_session.add(Project(id=project_id, name="Statement origin", owner_id="test"))
    await real_db_session.flush()

    base, head = Graph(), Graph()
    for n in range(20_000):
        cls = EX[f"C{n}"]
        for graph in (base, head):
            graph.add((cls, RDF.type, OWL.Class))
        head.add((cls, RDFS.label, Literal(f"Clase {n}", lang="es")))
    result = compare_graphs(base, head)
    service = StatementOriginService(real_db_session)
    batch = uuid4()
    recorded = await service.record(
        project_id=project_id,
        batch_id=batch,
        branch="draft/es",
        items=result.items[:15_000],
        source="draft_intake",
        user_id="test",
    )
    assert recorded == 15_000

    started = time.perf_counter()
    tagged = await service.tag(project_id, result, head_branch="draft/es")
    elapsed = time.perf_counter() - started

    origins = [item.origin for item in tagged]
    assert origins.count("ai") == 15_000
    assert origins.count("human") == 5_000
    assert {item.batch_id for item in tagged[:15_000]} == {str(batch)}
    assert elapsed < 10, f"tag took {elapsed:.2f}s"
