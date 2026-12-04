"""Exercise populated compare pages against PostgreSQL and a real bare Git repository."""

from __future__ import annotations

import cProfile
import os
import pstats
import sys
from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, event, insert, update

from ontokit import main
from ontokit.api.routes import compare
from ontokit.core.config import settings
from ontokit.core.database import async_session_maker, engine
from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.models.ai_proposed_statement import AIProposedStatement
from ontokit.models.compare_decision import CompareDecision
from ontokit.models.project import Project
from ontokit.services.compare_service import compare_cache, statement_hash
from tests.integration.conftest import needs_db

pytestmark = [pytest.mark.integration, needs_db]

PREDICATE = "http://www.w3.org/2000/01/rdf-schema#comment"


def _peak_rss_kib() -> int | None:
    if sys.platform == "linux":
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return None


@pytest.mark.asyncio
async def test_populated_compare_page_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A full walk is opt-in. The default fits the normal integration gate.
    scale = int(os.environ.get("ONTOKIT_COMPARE_BENCHMARK_CHANGES", "5000"))
    project_id, batch_id = uuid4(), uuid4()
    git = BareGitRepositoryService(base_path=str(tmp_path))
    monkeypatch.setattr(settings, "git_repos_base_path", str(tmp_path))
    subjects = [f"http://example.test/C{index:05}" for index in range(scale)]
    values = [f"Annotation {index}" for index in range(scale)]
    git.initialize_repository(
        project_id, b"", "ontology.ttl", "Bench", "bench@example.test", "Compare benchmark"
    )
    git.create_branch(project_id, "draft", "main")
    git.commit_changes(
        project_id,
        "".join(
            f'<{iri}> <{PREDICATE}> "{value}" .\n'
            for iri, value in zip(subjects, values, strict=True)
        ).encode(),
        "ontology.ttl",
        "Propose annotations",
        branch_name="draft",
    )
    base_sha, head_sha, _, _ = compare._resolve(git, project_id, "main", "draft")
    items = compare._compute(git, project_id, "ontology.ttl", base_sha, head_sha).items
    assert len(items) == scale
    compare_cache.clear()
    async with async_session_maker() as db:
        db.add(
            Project(
                id=project_id,
                name="Compare benchmark",
                owner_id="bench",
                is_public=True,
                source_file_path="ontology.ttl",
            )
        )
        await db.flush()
        await db.execute(
            insert(AIProposedStatement),
            [
                {
                    "project_id": project_id,
                    "batch_id": batch_id,
                    "branch": "draft",
                    "action": "add",
                    "subject": iri,
                    "predicate": PREDICATE,
                    "object_kind": "literal",
                    "object_value": value,
                    "statement_hash": statement_hash(iri, PREDICATE, "literal", value, None, None),
                    "source": "draft_intake",
                    "user_id": "bench",
                }
                for iri, value in zip(subjects, values, strict=True)
            ],
        )
        await db.execute(
            insert(CompareDecision),
            [
                {
                    "project_id": project_id,
                    "base_ref": "main",
                    "head_ref": "draft",
                    "change_id": item.change_id,
                    "decision": "accepted" if n % 4 == 0 else "rejected",
                    "base_sha": base_sha,
                    "head_sha": head_sha,
                    "user_id": "bench",
                }
                for n, item in enumerate(items[::2])
            ],
        )
        await db.commit()
    del items

    queries: list[str] = []
    hydrated: list[str] = []

    def statement(_conn, _cursor, sql, _parameters, _context, _many):  # type: ignore[no-untyped-def]
        if sql.lstrip().upper().startswith("SELECT"):
            queries.append(sql)

    def hydrate(instance: object, _context: object) -> None:
        hydrated.append(type(instance).__name__)

    url = f"/api/v1/projects/{project_id}/compare"
    event.listen(engine.sync_engine, "before_cursor_execute", statement)
    event.listen(CompareDecision, "load", hydrate)
    event.listen(AIProposedStatement, "load", hydrate)
    transport = httpx.ASGITransport(app=main.app)
    times: list[float] = []
    seen = set()
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            params = {"base": "main", "head": "draft", "limit": "500"}
            max_queries, max_hydrated = 0, 0
            for n in range(scale // 500):
                queries.clear()
                hydrated.clear()
                start = perf_counter()
                response = await client.get(url, params=params)
                times.append(perf_counter() - start)
                assert response.status_code == 200, response.text
                page = response.json()
                assert page["summary"]["by_origin"] == {"ai": scale}
                assert page["summary"]["by_decision"]["undecided"] == scale // 2
                assert page["total"] == scale
                seen.update(item["change_id"] for item in page["items"])
                if n:
                    max_queries = max(max_queries, len(queries))
                    max_hydrated = max(max_hydrated, len(hydrated))
                if page["next_cursor"]:
                    params["cursor"] = page["next_cursor"]
            assert page["next_cursor"] is None
            assert len(seen) == scale
            print(
                f"{scale=} cold={times[0]:.3f}s warm_median={median(times[1:]):.3f}s "
                f"warm_max={max(times[1:]):.3f}s walk={sum(times):.3f}s "
                f"{max_queries=} {max_hydrated=} peak_rss_kib={_peak_rss_kib()}",
                flush=True,
            )

            if os.environ.get("ONTOKIT_COMPARE_PROFILE"):
                params.pop("cursor", None)
                with cProfile.Profile() as profile:
                    await client.get(url, params=params)
                pstats.Stats(profile).strip_dirs().sort_stats("cumulative").print_stats(45)
            # Warm pages should issue a fixed number of set queries and hydrate
            # at most one full decision row per visible item. A per-row SQL
            # regression trips the query limit independently of host speed.
            assert max_queries <= 10
            assert max_hydrated <= 500
            assert median(times[1:]) < (0.30 if scale >= 50_000 else 0.15)
            if scale == 50_000:
                assert times[0] < 3.0

            # Writes from a separate transaction must invalidate the same warm
            # overlay, including callers that bypass the HTTP write routes.
            filtered = {"base": "main", "head": "draft", "origin": "ai", "limit": "1"}
            first = (await client.get(url, params=filtered)).json()
            item = first["items"][0]
            assert item["decision"] is not None
            async with async_session_maker() as db:
                await db.execute(
                    update(CompareDecision)
                    .where(
                        CompareDecision.project_id == project_id,
                        CompareDecision.change_id == item["change_id"],
                    )
                    .values(comment="Reviewed again")
                )
                before_commit = (await client.get(url, params=filtered)).json()["items"][0]
                assert before_commit["decision"]["comment"] is None
                await db.commit()
                after_commit = (await client.get(url, params=filtered)).json()["items"][0]
                assert after_commit["decision"]["comment"] == "Reviewed again"

                await db.execute(
                    update(AIProposedStatement)
                    .where(
                        AIProposedStatement.project_id == project_id,
                        AIProposedStatement.subject == item["entity"]["iri"],
                    )
                    .values(branch="other")
                )
                await db.commit()
            shifted = await client.get(url, params={**filtered, "cursor": first["next_cursor"]})
            assert shifted.status_code == 409, shifted.text
            fresh = (await client.get(url, params=filtered)).json()
            assert fresh["summary"]["by_origin"] == {"ai": scale - 1, "human": 1}
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", statement)
        event.remove(CompareDecision, "load", hydrate)
        event.remove(AIProposedStatement, "load", hydrate)
        compare_cache.clear()
        async with async_session_maker() as db:
            await db.execute(delete(Project).where(Project.id == project_id))
            await db.commit()
        await engine.dispose()
