"""Exercise populated compare pages against PostgreSQL and a real bare Git repository."""

from __future__ import annotations

import cProfile
import os
import pstats
import sys
from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, event, insert, update

from ontokit import main
from ontokit.api.routes import compare
from ontokit.core.auth import CurrentUser, get_current_user, get_current_user_optional
from ontokit.core.config import settings
from ontokit.core.database import async_session_maker, engine
from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.models.ai_proposed_statement import AIProposedStatement
from ontokit.models.compare_decision import CompareDecision
from ontokit.models.project import Project, ProjectMember
from ontokit.services.compare_service import compare_cache, statement_hash
from tests.integration.conftest import needs_db

pytestmark = [pytest.mark.integration, needs_db]

PREDICATE = "http://www.w3.org/2000/01/rdf-schema#comment"
ROOT = "http://example.test/Root"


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
    # Give the default scale a real hierarchy while preserving the larger list-only fixture.
    hierarchy = ""
    if scale == 5_000:
        hierarchy = (
            "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
            "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
            f"<{ROOT}> a owl:Class .\n"
            + "".join(f"<{iri}> a owl:Class ; rdfs:subClassOf <{ROOT}> .\n" for iri in subjects)
        )
    git.initialize_repository(
        project_id,
        hierarchy.encode(),
        "ontology.ttl",
        "Bench",
        "bench@example.test",
        "Compare benchmark",
    )
    git.create_branch(project_id, "draft", "main")
    git.commit_changes(
        project_id,
        (
            hierarchy
            + "".join(
                f'<{iri}> <{PREDICATE}> "{value}" .\n'
                for iri, value in zip(subjects, values, strict=True)
            )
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
        db.add(ProjectMember(project_id=project_id, user_id="bench", role="owner"))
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

            if scale == 5_000:
                await _check_review_route_budgets(client, url, scale, queries, hydrated)
                await _check_orphan_preview_budget(
                    client, url, project_id, git, hierarchy, queries, monkeypatch
                )

            # Writes from a separate transaction must invalidate the same warm
            # overlay, including callers that bypass the HTTP write routes.
            filtered = {"base": "main", "head": "draft", "origin": "ai", "limit": "1"}
            # Reviewer comments reach members only; the client below signs in.
            monkeypatch.setitem(
                main.app.dependency_overrides,
                get_current_user_optional,
                lambda: CurrentUser(id="bench"),
            )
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
                # Signed-out readers never see reviewer comments or IDs.
                monkeypatch.delitem(main.app.dependency_overrides, get_current_user_optional)
                anonymous = (await client.get(url, params=filtered)).json()["items"][0]
                assert anonymous["decision"]["comment"] is None
                assert anonymous["decision"]["user_id"] is None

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


async def _check_review_route_budgets(
    client: httpx.AsyncClient, url: str, scale: int, queries: list[str], hydrated: list[str]
) -> None:
    params = {"base": "main", "head": "draft", "subtree": ROOT}
    compare_cache.clear()
    expected_counts = {
        "matching": scale,
        "undecided": scale // 2,
        "accepted": scale // 8,
        "rejected": scale // 2 - scale // 8,
        "ai": scale,
        "needs_parent": 0,
    }
    for name, endpoint, extra, hydration_limit in (
        ("tree roots", "tree", {}, 0),
        ("tree children", "tree", {"parent": ROOT}, 0),
        ("next", "next", {"decision": "accepted"}, 1),
    ):
        review_times = []
        for _ in range(6):
            queries.clear()
            hydrated.clear()
            start = perf_counter()
            response = await client.get(f"{url}/{endpoint}", params={**params, **extra})
            review_times.append(perf_counter() - start)
            assert response.status_code == 200, response.text
            assert len(queries) <= 10
            assert len(hydrated) <= hydration_limit
            body = response.json()
            if name == "tree roots":
                (root,) = body["nodes"]
                assert root["iri"] == ROOT
                assert root["counts"] == {
                    **expected_counts,
                    **{f"self_{field}": 0 for field in expected_counts},
                }
            elif name == "tree children":
                counts = [node["counts"] for node in body["nodes"]]
                assert len(counts) == scale
                assert all(row["matching"] == row["self_matching"] == 1 for row in counts)
                for field, total in expected_counts.items():
                    assert all(row[field] == row[f"self_{field}"] for row in counts)
                    assert sum(row[field] for row in counts) == total
            else:
                assert body["change"]["decision"]["state"] == "current"
                assert body["path"] == [ROOT, body["change"]["entity"]["iri"]]
        warm_median = median(review_times[1:])
        print(f"{name} first={review_times[0]:.3f}s warm_median={warm_median:.3f}s", flush=True)
        assert review_times[0] < 3.0
        assert warm_median < 0.15


async def _check_orphan_preview_budget(
    client: httpx.AsyncClient,
    url: str,
    project_id: UUID,
    git: BareGitRepositoryService,
    hierarchy: str,
    queries: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = "http://example.test/AddedParent"
    draft = hierarchy + f"<{parent}> a owl:Class ; rdfs:subClassOf <{ROOT}> .\n"
    draft += "".join(
        f"<http://example.test/Child{i:03}> a owl:Class ; rdfs:subClassOf <{parent}> .\n"
        for i in range(200)
    )
    draft += "".join(f'<{ROOT}> <{PREDICATE}> "Note {i}" .\n' for i in range(4598))
    branch = "orphan-preview"
    git.create_branch(project_id, branch, "main")
    git.commit_changes(
        project_id, draft.encode(), "ontology.ttl", "Add subtree", branch_name=branch
    )
    base_sha, head_sha, _, _ = compare._resolve(git, project_id, "main", branch)
    result = compare._compute(git, project_id, "ontology.ttl", base_sha, head_sha)
    assert len(result.items) == 5_000
    compare_cache.clear()
    monkeypatch.setitem(
        main.app.dependency_overrides, get_current_user, lambda: CurrentUser(id="bench")
    )
    body = {
        "base": "main",
        "head": branch,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "decision": "rejected",
        "filters": {"entity": [parent], "change_type": ["entity_added"]},
    }
    times = []
    for _ in range(6):
        queries.clear()
        start = perf_counter()
        response = await client.post(f"{url}/decisions/preview", json=body)
        times.append(perf_counter() - start)
        assert response.status_code == 200, response.text
        assert len(queries) <= 10
        preview = response.json()
        assert preview["will_change"] == 202
        assert len(preview["orphans"]) == 200
        assert all(orphan["suggested_parents"][0]["iri"] == ROOT for orphan in preview["orphans"])
    warm_median = median(times[1:])
    print(f"orphan preview first={times[0]:.3f}s warm_median={warm_median:.3f}s", flush=True)
    assert times[0] < 3.0
    assert warm_median < 0.15
