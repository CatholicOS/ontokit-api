"""Orphan-policy writes racing each other and /compare/apply on real PostgreSQL.

Every race runs through the ASGI app with separate database sessions, so the
branch advisory locks, the compare-and-swap on the draft head, and the
decision ledger behave as they do in production. After each round the
invariants below must hold:

- no pull-request branch holds a class that lost every named parent it had in
  the base or the draft;
- no accepted mark depends on a rejected declaration or links to a rejected class;
- ``needs_parent`` flags match the decisions;
- no response is a server error, and Git passes ``fsck``.

``ORPHAN_RACE_ITERATIONS`` raises or lowers the round count (default 50).
"""

from __future__ import annotations

import asyncio
import itertools
import os
import random
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import Request
from rdflib import RDF, RDFS, Graph, URIRef
from rdflib.namespace import OWL
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ontokit.api.routes.compare import get_git
from ontokit.core import auth
from ontokit.core.config import settings
from ontokit.core.database import get_db
from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.main import app
from ontokit.models.compare_decision import CompareDecision
from ontokit.models.project import Project, ProjectMember
from ontokit.models.pull_request import PullRequest
from ontokit.services.compare_service import compare_cache
from tests.integration.conftest import needs_db

pytestmark = [pytest.mark.integration, needs_db]

ITERATIONS = int(os.environ.get("ORPHAN_RACE_ITERATIONS", "50"))
EX = "http://example.test/"
PREFIXES = (
    "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
    "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
    "@prefix ex: <http://example.test/> .\n"
)
BASE = (
    PREFIXES
    + """
ex:Root a owl:Class ; rdfs:label "Root" .
ex:Animal a owl:Class ; rdfs:subClassOf ex:Root ; rdfs:label "Animal" .
ex:Plant a owl:Class ; rdfs:subClassOf ex:Root ; rdfs:label "Plant" .
ex:Fungus a owl:Class ; rdfs:subClassOf ex:Root ; rdfs:label "Fungus" .
"""
)
DRAFT = (
    BASE
    + """
ex:Mammal a owl:Class ; rdfs:subClassOf ex:Animal ; rdfs:label "Mammal" .
ex:Cat a owl:Class ; rdfs:subClassOf ex:Mammal ; rdfs:label "Cat" .
ex:Reptile a owl:Class ; rdfs:subClassOf ex:Animal ; rdfs:label "Reptile" .
ex:Gecko a owl:Class ; rdfs:subClassOf ex:Reptile ; rdfs:label "Gecko" .
ex:Iguana a owl:Class ; rdfs:subClassOf ex:Reptile ; rdfs:label "Iguana" .
ex:Basilisk a owl:Class ; rdfs:subClassOf ex:Reptile, ex:Fungus ; rdfs:label "Basilisk" .
ex:Tuatara a owl:Class ; rdfs:subClassOf ex:Reptile ; rdfs:label "Tuatara" .
ex:Hatchling a owl:Class ; rdfs:subClassOf ex:Tuatara ; rdfs:label "Hatchling" .
"""
)
POLICIES = ("reject_descendants", "reparent", "leave_undecided")
FILENAME = "ontology.ttl"


class Env:
    def __init__(self, factory: async_sessionmaker[AsyncSession], git: BareGitRepositoryService):
        self.factory = factory
        self.git = git
        self.client: httpx.AsyncClient
        self.statuses: list[tuple[str, int]] = []

    async def seed(self) -> UUID:
        project_id = uuid4()
        self.git.initialize_repository(
            project_id, BASE.encode(), FILENAME, "Race", "race@example.test", "Seed base"
        )
        self.git.create_branch(project_id, "draft", "main")
        self.git.commit_changes(
            project_id, DRAFT.encode(), FILENAME, "Draft changes", branch_name="draft"
        )
        async with self.factory() as db:
            db.add(
                Project(
                    id=project_id,
                    name="Orphan race",
                    owner_id="reviewer-a",
                    is_public=True,
                    source_file_path=FILENAME,
                )
            )
            await db.flush()
            db.add_all(
                [
                    ProjectMember(project_id=project_id, user_id="reviewer-a", role="owner"),
                    ProjectMember(project_id=project_id, user_id="reviewer-b", role="editor"),
                ]
            )
            await db.commit()
        return project_id

    async def call(
        self, label: str, method: str, url: str, user: str = "reviewer-a", **kwargs: Any
    ) -> httpx.Response:
        # A random start delay lets either order, and real overlap, occur across rounds.
        await asyncio.sleep(random.uniform(0, 0.04))
        response = await self.client.request(method, url, headers={"x-test-user": user}, **kwargs)
        self.statuses.append((label, response.status_code))
        return response

    async def listing(self, project_id: UUID, head: str = "draft") -> dict[str, Any]:
        response = await self.call(
            "listing",
            "GET",
            f"/api/v1/projects/{project_id}/compare",
            params={"base": "main", "head": head, "limit": 500},
        )
        assert response.status_code == 200, response.text
        return response.json()  # type: ignore[no-any-return]


@pytest_asyncio.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Env]:
    monkeypatch.setattr(settings, "git_repos_base_path", str(tmp_path))
    url = os.environ["DATABASE_URL"]
    engine = create_async_engine(url, pool_size=20, max_overflow=40)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    git = BareGitRepositoryService(base_path=str(tmp_path))

    async def _db() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    async def _user(request: Request) -> auth.CurrentUser:
        name = request.headers.get("x-test-user", "reviewer-a")
        return auth.CurrentUser(id=name, email=f"{name}@example.test", name=name, username=name)

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_git] = lambda: git
    app.dependency_overrides[auth.get_current_user] = _user
    app.dependency_overrides[auth.get_current_user_optional] = _user
    compare_cache.clear()
    holder = Env(factory, git)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        holder.client = client
        yield holder
    for dependency in (get_db, get_git, auth.get_current_user, auth.get_current_user_optional):
        app.dependency_overrides.pop(dependency, None)
    compare_cache.clear()
    await engine.dispose()


def _decisions(project_id: UUID) -> str:
    return f"/api/v1/projects/{project_id}/compare/decisions"


def _target(listing: dict[str, Any]) -> dict[str, Any]:
    return {
        "base": "main",
        "head": "draft",
        "base_sha": listing["base_sha"],
        "head_sha": listing["head_sha"],
    }


def _entity_changes(listing: dict[str, Any], *names: str) -> list[str]:
    return [
        item["change_id"]
        for item in listing["items"]
        if item["entity"]["iri"].removeprefix(EX) in names
    ]


def _declaration(listing: dict[str, Any], name: str) -> str:
    return next(
        item["change_id"]
        for item in listing["items"]
        if item["entity"]["iri"] == EX + name and item["change_type"] == "entity_added"
    )


async def _put(
    env: Env,
    project_id: UUID,
    listing: dict[str, Any],
    ids: list[str],
    decision: str,
    label: str,
    user: str = "reviewer-a",
    **extra: Any,
) -> httpx.Response:
    return await env.call(
        label,
        "PUT",
        _decisions(project_id),
        user,
        json={
            **_target(listing),
            "decisions": [{"change_id": change, "decision": decision} for change in ids],
            **extra,
        },
    )


async def _accept_baseline(env: Env, project_id: UUID) -> dict[str, Any]:
    """Accept Mammal, Cat, and Reptile so an apply has real content, then reload."""
    listing = await env.listing(project_id)
    response = await _put(
        env,
        project_id,
        listing,
        _entity_changes(listing, "Mammal", "Cat", "Reptile"),
        "accepted",
        "baseline",
    )
    assert response.status_code == 200, response.text
    return await env.listing(project_id)


def _named_parents(graph: Graph) -> dict[str, set[str]]:
    parents: dict[str, set[str]] = {}
    for cls in graph.subjects(RDF.type, OWL.Class):
        if isinstance(cls, URIRef):
            parents[str(cls)] = {
                str(p)
                for p in graph.objects(cls, RDFS.subClassOf)
                if isinstance(p, URIRef) and p != OWL.Thing
            }
    return parents


def _graph(git: BareGitRepositoryService, project_id: UUID, ref: str) -> Graph:
    graph = Graph()
    graph.parse(data=git.get_repository(project_id).read_file(ref, FILENAME), format="turtle")
    return graph


def _current(item: dict[str, Any]) -> str | None:
    decision = item.get("decision")
    if decision is None or decision.get("state") != "current":
        return None
    return decision["decision"]  # type: ignore[no-any-return]


async def _check_invariants(env: Env, project_id: UUID) -> None:
    git = env.git
    # Server errors never occur, in any step of any race.
    assert all(code < 500 for _, code in env.statuses), env.statuses
    # Git is intact: no half-written object, ref, or tree.
    repo_path = git.get_repository(project_id).repo_path
    fsck = subprocess.run(
        ["git", "-C", str(repo_path), "fsck", "--strict", "--no-dangling"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert fsck.returncode == 0, fsck.stderr

    listing = await env.listing(project_id)
    items = listing["items"]
    decl = {
        item["entity"]["iri"]: item
        for item in items
        if item["change_type"] == "entity_added" and item["entity"]["type"] == "class"
    }
    by_id = {item["change_id"]: item for item in items}
    for item in items:
        if _current(item) != "accepted":
            continue
        for dep in item["depends_on_ids"] or ([item["depends_on"]] if item["depends_on"] else []):
            assert _current(by_id[dep]) != "rejected", (
                f"accepted {item['change_id']} needs rejected"
            )
        if item["change_type"] == "parent_added" and item["after"]:
            target = decl.get(item["after"]["value"])
            assert target is None or _current(target) != "rejected", (
                f"accepted link to rejected {item['after']['value']}"
            )
    for item in items:
        if not item["needs_parent"]:
            continue
        assert _current(decl[item["entity"]["iri"]]) != "rejected", "flagged yet rejected"
        for link in items:
            if (
                link["entity"]["iri"] == item["entity"]["iri"]
                and link["change_type"] == "parent_added"
                and _current(link) == "accepted"
                and link["after"]
            ):
                parent = decl.get(link["after"]["value"])
                assert parent is not None and _current(parent) == "rejected", (
                    f"flagged {item['entity']['iri']} has a viable accepted parent"
                )

    # The draft keeps every parent link it had: reparent only replaces.
    original = _named_parents(Graph().parse(data=DRAFT, format="turtle"))
    base = _named_parents(Graph().parse(data=BASE, format="turtle"))
    draft = _named_parents(_graph(git, project_id, "draft"))
    for cls, parents in original.items():
        if cls in draft and parents:
            assert draft[cls], f"draft lost every parent of {cls}"

    # Pull-request branches never hold a parentless class that had a parent.
    async with env.factory() as db:
        branches = list(
            await db.scalars(
                select(PullRequest.source_branch).where(PullRequest.project_id == project_id)
            )
        )
        rows = list(
            await db.scalars(
                select(CompareDecision).where(CompareDecision.project_id == project_id)
            )
        )
    assert all(row.decision in ("accepted", "rejected", "pending") for row in rows)
    for branch in branches:
        reviewed = _named_parents(_graph(git, project_id, branch))
        for cls, parents in reviewed.items():
            had = original.get(cls) or base.get(cls) or draft.get(cls)
            assert not had or parents, f"{branch} holds parentless {cls}"


async def _apply(env: Env, project_id: UUID, label: str = "apply") -> httpx.Response:
    listing = await env.listing(project_id)
    return await env.call(
        label,
        "POST",
        f"/api/v1/projects/{project_id}/compare/apply",
        json=_target(listing),
    )


def _write_body(
    listing: dict[str, Any], ids: list[str], decision: str, policy: str | None, parent: str | None
) -> dict[str, Any]:
    body: dict[str, Any] = {
        **_target(listing),
        "decisions": [{"change_id": change, "decision": decision} for change in ids],
    }
    if policy:
        body["orphan_policy"] = policy
    if parent and policy == "reparent":
        body["orphan_parent"] = parent
    return body


@pytest.mark.asyncio
async def test_two_reviewers_choose_different_policies_for_one_parent(env: Env) -> None:
    pairs = list(itertools.permutations(POLICIES, 2))
    for round_number in range(ITERATIONS):
        env.statuses.clear()
        project_id = await env.seed()
        listing = await _accept_baseline(env, project_id)
        reptile = [_declaration(listing, "Reptile")]
        first, second = pairs[round_number % len(pairs)]
        results = await asyncio.gather(
            env.call(
                "reviewer-a",
                "PUT",
                _decisions(project_id),
                "reviewer-a",
                json=_write_body(listing, reptile, "rejected", first, EX + "Plant"),
            ),
            env.call(
                "reviewer-b",
                "PUT",
                _decisions(project_id),
                "reviewer-b",
                json=_write_body(listing, reptile, "rejected", second, EX + "Fungus"),
            ),
        )
        codes = sorted(r.status_code for r in results)
        assert codes[0] == 200, [r.text for r in results]
        assert codes[1] in (200, 409), [r.text for r in results]
        for response in results:
            if response.status_code == 409:
                detail = response.json()["detail"]
                assert isinstance(detail, dict) and ("base_sha" in detail or "code" in detail)
        await _apply(env, project_id)
        await _check_invariants(env, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", POLICIES)
async def test_reject_parent_races_accept_child(env: Env, policy: str) -> None:
    for _ in range(ITERATIONS):
        env.statuses.clear()
        project_id = await env.seed()
        listing = await _accept_baseline(env, project_id)
        reptile = [_declaration(listing, "Reptile")]
        gecko = _entity_changes(listing, "Gecko")
        results = await asyncio.gather(
            env.call(
                "reject-parent",
                "PUT",
                _decisions(project_id),
                "reviewer-a",
                json=_write_body(listing, reptile, "rejected", policy, EX + "Animal"),
            ),
            env.call(
                "accept-child",
                "PUT",
                _decisions(project_id),
                "reviewer-b",
                json=_write_body(listing, gecko, "accepted", None, None),
            ),
        )
        for response in results:
            assert response.status_code in (200, 409, 422), response.text
        await _apply(env, project_id)
        await _check_invariants(env, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", POLICIES)
async def test_orphan_policy_write_races_apply(env: Env, policy: str) -> None:
    for _ in range(ITERATIONS):
        env.statuses.clear()
        project_id = await env.seed()
        listing = await _accept_baseline(env, project_id)
        reptile = [_declaration(listing, "Reptile")]
        write, apply = await asyncio.gather(
            env.call(
                "policy-write",
                "PUT",
                _decisions(project_id),
                "reviewer-a",
                json=_write_body(listing, reptile, "rejected", policy, EX + "Animal"),
            ),
            env.call(
                "racing-apply",
                "POST",
                f"/api/v1/projects/{project_id}/compare/apply",
                "reviewer-b",
                json=_target(listing),
            ),
        )
        assert write.status_code in (200, 409), write.text
        assert apply.status_code in (200, 201, 409, 422), apply.text
        await _apply(env, project_id, "final-apply")
        await _check_invariants(env, project_id)


@pytest.mark.asyncio
async def test_two_reparent_writes_race_on_the_draft_head(env: Env) -> None:
    for round_number in range(ITERATIONS):
        env.statuses.clear()
        project_id = await env.seed()
        listing = await _accept_baseline(env, project_id)
        reptile = [_declaration(listing, "Reptile")]
        original_head = listing["head_sha"]
        targets = (
            (EX + "Animal", EX + "Mammal") if round_number % 2 else (EX + "Mammal", EX + "Animal")
        )
        results = await asyncio.gather(
            *(
                env.call(
                    f"reparent-{n}",
                    "PUT",
                    _decisions(project_id),
                    ("reviewer-a", "reviewer-b")[n],
                    json=_write_body(listing, reptile, "rejected", "reparent", target),
                )
                for n, target in enumerate(targets)
            )
        )
        winners = [r for r in results if r.status_code == 200]
        losers = [r for r in results if r.status_code != 200]
        assert len(winners) == 1, [(r.status_code, r.text) for r in results]
        assert len(losers) == 1 and losers[0].status_code == 409, losers[0].text
        detail = losers[0].json()["detail"]
        assert (isinstance(detail, dict) and {"base_sha", "head_sha"} <= detail.keys()) or (
            detail == "The compared refs moved."
        ), detail
        head = winners[0].json()["head_sha"]
        repo = env.git.get_repository(project_id)
        assert repo.get_branch_commit_hash("draft") == head != original_head
        # Exactly one commit above the head the reviewers saw: no half-applied write.
        commit = repo.repo.revparse_single(head)
        assert [str(parent) for parent in commit.parent_ids] == [original_head]  # type: ignore[attr-defined]
        winner_target = targets[results.index(winners[0])]
        draft = _graph(env.git, project_id, "draft")
        for child in ("Gecko", "Iguana", "Tuatara"):
            assert (URIRef(EX + child), RDFS.subClassOf, URIRef(EX + "Reptile")) in draft
        assert (URIRef(EX + "Reptile"), RDFS.subClassOf, URIRef(EX + "Animal")) in draft
        assert winner_target in (EX + "Animal", EX + "Mammal")
        await _apply(env, project_id)
        await _check_invariants(env, project_id)


@pytest.mark.asyncio
async def test_reparent_failure_restores_the_draft_head(env: Env) -> None:
    from ontokit.services.compare_decision_service import CompareDecisionService

    for _ in range(ITERATIONS):
        env.statuses.clear()
        project_id = await env.seed()
        listing = await _accept_baseline(env, project_id)
        reptile = [_declaration(listing, "Reptile")]
        repo = env.git.get_repository(project_id)
        before = repo.get_branch_commit_hash("draft")
        body = _write_body(listing, reptile, "rejected", "reparent", EX + "Animal")
        with patch.object(
            CompareDecisionService, "upsert", side_effect=RuntimeError("injected failure")
        ):
            failed = await env.call("injected", "PUT", _decisions(project_id), json=body)
        assert failed.status_code == 503, failed.text
        assert repo.get_branch_commit_hash("draft") == before
        compare_cache.clear()
        retried = await env.call("retry", "PUT", _decisions(project_id), json=body)
        assert retried.status_code == 200, retried.text
        assert retried.json()["head_sha"] != before
        # 503 is the documented failure here; everything else stays below 500.
        assert [code for label, code in env.statuses if label != "injected"] and all(
            code < 500 for label, code in env.statuses if label != "injected"
        )
        env.statuses[:] = [(label, code) for label, code in env.statuses if label != "injected"]
        await _check_invariants(env, project_id)


@pytest.mark.asyncio
async def test_branch_head_compare_and_swap_admits_one_writer(env: Env) -> None:
    from ontokit.git.bare_repository import BranchHeadMismatchError

    for _ in range(ITERATIONS):
        project_id = await env.seed()
        repo = env.git.get_repository(project_id)
        head = repo.get_branch_commit_hash("draft")

        def write(tag: str, project_id: UUID = project_id, head: str = head) -> str | None:
            try:
                env.git.commit_changes(
                    project_id=project_id,
                    ontology_content=(
                        DRAFT + f'ex:Extra{tag} a owl:Class ; rdfs:label "{tag}" .\n'
                    ).encode(),
                    filename=FILENAME,
                    message=f"racer {tag}",
                    branch_name="draft",
                    expected_head=head,
                )
                return tag
            except BranchHeadMismatchError:
                return None

        outcomes = await asyncio.gather(
            asyncio.to_thread(write, "A"), asyncio.to_thread(write, "B")
        )
        assert sorted(o for o in outcomes if o) in (["A"], ["B"]), outcomes
        winner = next(o for o in outcomes if o)
        draft = _graph(env.git, project_id, "draft")
        assert (URIRef(EX + f"Extra{winner}"), RDF.type, OWL.Class) in draft
        assert (
            len(list(draft.subjects(RDF.type, OWL.Class)))
            == len(list(Graph().parse(data=DRAFT, format="turtle").subjects(RDF.type, OWL.Class)))
            + 1
        )
