"""Draft intake to compare through the real HTTP application on PostgreSQL.

PostgreSQL, Git, the branch lock, the ledger, and the origin resolver are real.
Authentication and the Redis metering client are substituted.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select

from ontokit import main
from ontokit.api.routes import compare, drafts
from ontokit.core.auth import CurrentUser, get_current_user, get_current_user_optional
from ontokit.core.config import settings
from ontokit.core.database import async_session_maker, engine
from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.models.ai_proposed_statement import AIProposedStatement
from ontokit.models.branch_metadata import BranchMetadata
from ontokit.models.project import Project, ProjectMember
from ontokit.services.compare_service import compare_cache

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set"),
]

USER = CurrentUser(id="draft-editor", name="Dana Draft", email="dana@example.test")
ORIGINAL = b"""@prefix : <http://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
:Contract a owl:Class ; rdfs:label "Contract"@en ; rdfs:comment "Old note" .
:Party a owl:Class ; rdfs:label "Party"@en .
"""
ENRICHED = b"""@prefix : <http://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
:Contract a owl:Class ; rdfs:label "Contract"@en ; rdfs:label "Contrato"@es ;
    rdfs:comment "New note" ; rdfs:seeAlso :Party .
:Party a owl:Class ; rdfs:label "Party"@en ; rdfs:label "Parte"@es .
:Lease a owl:Class ; rdfs:label "Lease"@en ; rdfs:subClassOf :Contract .
"""


@pytest_asyncio.fixture
async def project_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[UUID]:
    pid = uuid4()
    # Services that build their own Git service (pull requests) read this path.
    monkeypatch.setattr(settings, "git_repos_base_path", str(tmp_path))
    git = BareGitRepositoryService(base_path=str(tmp_path))
    git.initialize_repository(
        project_id=pid,
        ontology_content=ORIGINAL,
        filename="ontology.ttl",
        author_name="Owner",
        author_email="owner@example.test",
        project_name="Round trip",
    )
    async with async_session_maker() as db:
        project = Project(
            id=pid, name="Round trip", owner_id="owner", source_file_path="ontology.ttl"
        )
        project.members.append(ProjectMember(user_id=USER.id, role="editor"))
        db.add(project)
        await db.commit()

    meter = AsyncMock()
    meter.incr.return_value = 1
    meter.expire.return_value = True
    monkeypatch.setattr(drafts, "_get_redis", lambda: meter)
    main.app.dependency_overrides[get_current_user] = lambda: USER
    main.app.dependency_overrides[get_current_user_optional] = lambda: USER
    main.app.dependency_overrides[drafts.get_git] = lambda: git
    main.app.dependency_overrides[compare.get_git] = lambda: git
    compare_cache.clear()
    try:
        yield pid
    finally:
        main.app.dependency_overrides.clear()
        compare_cache.clear()
        async with async_session_maker() as db:
            await db.execute(delete(Project).where(Project.id == pid))
            await db.commit()
        # Pooled connections belong to this test's event loop.
        await engine.dispose()


@pytest.mark.asyncio
async def test_draft_changes_read_as_ai_in_compare(project_id: UUID) -> None:
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            f"/api/v1/projects/{project_id}/drafts",
            files={"file": ("enriched.ttl", ENRICHED)},
            data={"name": "es", "model": "stub-model"},
        )
        assert created.status_code == 201, created.text
        draft = created.json()

        compare_cache.clear()  # Force a fresh comparison from the committed file.
        listed = await client.get(draft["compare_url"])
        assert listed.status_code == 200, listed.text
        body = listed.json()

    assert body["head_sha"] == draft["head_sha"]
    assert body["total"] == draft["changes"] == 7
    assert {(i["origin"], i["batch_id"]) for i in body["items"]} == {("ai", draft["batch_id"])}

    async with async_session_maker() as db:
        stored = await db.scalar(
            select(func.count())
            .select_from(AIProposedStatement)
            .where(AIProposedStatement.project_id == project_id)
        )
    # Six single-sided changes plus both sides of the comment change.
    assert stored == draft["statements_recorded"] == 8


@pytest.mark.asyncio
async def test_review_applies_only_accepted_changes_as_a_pull_request(project_id: UUID) -> None:
    from ontokit.models.pull_request import PullRequest

    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        draft = (
            await client.post(
                f"/api/v1/projects/{project_id}/drafts",
                files={"file": ("enriched.ttl", ENRICHED)},
                data={"name": "es"},
            )
        ).json()
        listing = (await client.get(draft["compare_url"])).json()
        target = {
            "base": "main",
            "head": draft["branch"],
            "base_sha": listing["base_sha"],
            "head_sha": listing["head_sha"],
        }
        spanish = await client.post(
            f"/api/v1/projects/{project_id}/compare/decisions/bulk",
            json={**target, "filters": {"language": ["es"]}, "decision": "accepted"},
        )
        assert spanish.json() == {"updated": 2, "closure_applied": 0}
        lease = [i for i in listing["items"] if i["entity"]["label"] == "Lease"]
        rejected = await client.put(
            f"/api/v1/projects/{project_id}/compare/decisions",
            json={
                **target,
                "decisions": [{"change_id": i["change_id"], "decision": "rejected"} for i in lease],
            },
        )
        assert rejected.status_code == 200, rejected.text

        applied = await client.post(f"/api/v1/projects/{project_id}/compare/apply", json=target)
        assert applied.status_code == 201, applied.text
        result = applied.json()
        review = (
            await client.get(
                f"/api/v1/projects/{project_id}/compare",
                params={"base": "main", "head": result["branch"]},
            )
        ).json()

    assert result["applied"] == 2
    assert sorted(i["after"]["value"] for i in review["items"]) == ["Contrato", "Parte"]
    async with async_session_maker() as db:
        pull_request = await db.scalar(
            select(PullRequest).where(
                PullRequest.project_id == project_id,
                PullRequest.pr_number == result["pull_request_number"],
            )
        )
        owners = dict(
            (
                await db.execute(
                    select(BranchMetadata.branch_name, BranchMetadata.created_by_id).where(
                        BranchMetadata.project_id == project_id
                    )
                )
            ).all()
        )
    assert pull_request is not None
    assert (pull_request.source_branch, pull_request.target_branch) == (result["branch"], "main")
    # The caller owns both generated branches, so an editor may delete them.
    assert owners == {draft["branch"]: USER.id, result["branch"]: USER.id}


@pytest.mark.asyncio
async def test_concurrent_decisions_and_apply_never_ship_a_rejected_change(
    project_id: UUID,
) -> None:
    """Overlapping writers in opposite ID order, then a reject racing the apply."""
    import asyncio

    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        draft = (
            await client.post(
                f"/api/v1/projects/{project_id}/drafts",
                files={"file": ("enriched.ttl", ENRICHED)},
                data={"name": "race"},
            )
        ).json()
        listing = (await client.get(draft["compare_url"])).json()
        target = {
            "base": "main",
            "head": draft["branch"],
            "base_sha": listing["base_sha"],
            "head_sha": listing["head_sha"],
        }
        ids = sorted(i["change_id"] for i in listing["items"])
        url = f"/api/v1/projects/{project_id}/compare/decisions"

        async def mark(order: list[str], decision: str) -> httpx.Response:
            body = {**target, "decisions": [{"change_id": c, "decision": decision} for c in order]}
            return await client.put(url, json=body)

        writes = await asyncio.gather(
            *(mark(ids if n % 2 else ids[::-1], "accepted") for n in range(8))
        )
        assert [w.status_code for w in writes] == [200] * 8, [w.text for w in writes]

        victim = next(i for i in listing["items"] if (i["after"] or {}).get("value") == "Parte")
        applied, rejected = await asyncio.gather(
            client.post(f"/api/v1/projects/{project_id}/compare/apply", json=target),
            mark([victim["change_id"]], "rejected"),
        )
        assert rejected.status_code == 200, rejected.text
        # The apply either finished before the reject or refused the changed acceptance.
        assert applied.status_code in (201, 409), applied.text
        if applied.status_code == 201:
            result = applied.json()
            review = (
                await client.get(
                    f"/api/v1/projects/{project_id}/compare",
                    params={"base": "main", "head": result["branch"]},
                )
            ).json()
            shipped = {(i["change_type"], (i["after"] or {}).get("value")) for i in review["items"]}
            assert result["applied"] in (len(ids), len(ids) - 1)
            assert (("label_added", "Parte") in shipped) == (result["applied"] == len(ids))

        stored = (
            await client.get(url, params={"base": "main", "head": draft["branch"], "limit": 500})
        ).json()
    assert len(stored["items"]) == len(ids)
    by_id = {m["change_id"]: m["decision"] for m in stored["items"]}
    assert by_id[victim["change_id"]] == "rejected"
    assert set(by_id.values()) == {"accepted", "rejected"}


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["closed", "merged"])
async def test_apply_reuses_and_refreshes_the_review_pull_request(
    project_id: UUID, terminal: str
) -> None:
    import asyncio

    from ontokit.models.pull_request import PullRequest

    compare_url = f"/api/v1/projects/{project_id}/compare"
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        draft = (
            await client.post(
                f"/api/v1/projects/{project_id}/drafts",
                files={"file": ("enriched.ttl", ENRICHED)},
            )
        ).json()
        listing = (await client.get(draft["compare_url"])).json()
        params = {"base": "main", "head": draft["branch"]}
        target = {**params, "base_sha": listing["base_sha"], "head_sha": listing["head_sha"]}
        spanish = [i for i in listing["items"] if i["language"] == "es"]

        async def decide(item: dict, **mark: str) -> None:
            response = await client.put(
                f"{compare_url}/decisions",
                json={**target, "decisions": [{"change_id": item["change_id"], **mark}]},
            )
            assert response.status_code == 200, response.text

        async def apply() -> httpx.Response:
            return await client.post(f"{compare_url}/apply", json=target)

        await decide(spanish[0], decision="accepted")
        one, two = sorted(await asyncio.gather(apply(), apply()), key=lambda r: r.status_code)
        assert (one.status_code, two.status_code) == (200, 201), (one.text, two.text)
        reused, created = one.json(), two.json()
        assert created["already_existed"] is False
        assert reused == {**created, "already_existed": True}
        summary = (await client.get(compare_url, params=params)).json()["summary"]
        assert summary["pull_request"] == {
            "id": created["pull_request_id"],
            "number": created["pull_request_number"],
            "branch": created["branch"],
            "status": "open",
        }

        await decide(spanish[1], decision="accepted", edited_value="Reviewed")
        refreshed = await apply()
        assert refreshed.status_code == 200, refreshed.text
        result = refreshed.json()
        assert result["already_existed"] is True
        assert result["pull_request_id"] == created["pull_request_id"]
        assert result["branch"] == created["branch"]
        assert result["commit_sha"] != created["commit_sha"]
        assert result["applied"] == 2
        review = (
            await client.get(compare_url, params={"base": "main", "head": result["branch"]})
        ).json()
        assert "Reviewed" in {i["after"]["value"] for i in review["items"]}

        async with async_session_maker() as db:
            pr = await db.get(PullRequest, UUID(created["pull_request_id"]))
            assert pr is not None
            pr.status = terminal
            await db.commit()

        assert (await apply()).json() == result
        await decide(spanish[1], decision="rejected")
        replacement = await apply()
        assert replacement.status_code == 201, replacement.text
        assert replacement.json()["pull_request_id"] != created["pull_request_id"]
        assert replacement.json()["branch"] != created["branch"]

    async with async_session_maker() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(PullRequest)
            .where(PullRequest.project_id == project_id)
        )
    assert count == 2


@pytest.mark.asyncio
async def test_apply_recovers_a_review_branch_left_ahead_by_an_interrupted_apply(
    project_id: UUID,
) -> None:
    """A crash between the Git commit and the receipt must not block later applies."""
    git = main.app.dependency_overrides[compare.get_git]()
    compare_url = f"/api/v1/projects/{project_id}/compare"
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        draft = (
            await client.post(
                f"/api/v1/projects/{project_id}/drafts",
                files={"file": ("enriched.ttl", ENRICHED)},
            )
        ).json()
        listing = (await client.get(draft["compare_url"])).json()
        target = {
            "base": "main",
            "head": draft["branch"],
            "base_sha": listing["base_sha"],
            "head_sha": listing["head_sha"],
        }
        spanish = [i for i in listing["items"] if i["language"] == "es"]

        async def accept(item: dict) -> None:
            response = await client.put(
                f"{compare_url}/decisions",
                json={
                    **target,
                    "decisions": [{"change_id": item["change_id"], "decision": "accepted"}],
                },
            )
            assert response.status_code == 200, response.text

        await accept(spanish[0])
        created = (await client.post(f"{compare_url}/apply", json=target)).json()
        repo = git.get_repository(project_id)
        filename = "ontology.ttl"
        content = repo.read_file(created["commit_sha"], filename)

        def stray(message: str) -> str:
            return str(
                git.commit_changes(
                    project_id=project_id,
                    ontology_content=content + b"\n# interrupted\n",
                    filename=filename,
                    message=message,
                    author_name="A",
                    author_email="a@example.test",
                    branch_name=created["branch"],
                ).hash
            )

        # The process died after this commit and before the receipt was stored.
        lost = stray(f"Apply 2 accepted changes from {draft['branch']}")
        await accept(spanish[1])
        healed = await client.post(f"{compare_url}/apply", json=target)
        assert healed.status_code == 200, healed.text
        result = healed.json()
        assert result["applied"] == 2
        commit = repo.repo[result["commit_sha"]]
        assert str(commit.parent_ids[0]) == created["commit_sha"]
        assert lost not in {str(parent) for parent in commit.parent_ids}

        # A person's commit on the review branch is never discarded.
        kept = stray("Fix a typo by hand")
        await client.put(
            f"{compare_url}/decisions",
            json={
                **target,
                "decisions": [{"change_id": spanish[1]["change_id"], "decision": "rejected"}],
            },
        )
        refused = await client.post(f"{compare_url}/apply", json=target)
        assert refused.status_code == 409, refused.text
        assert repo.get_branch_commit_hash(created["branch"]) == kept
