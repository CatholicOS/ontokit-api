"""Route tests for GET /api/v1/projects/{id}/compare against a real bare repository."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from ontokit.api.routes.compare import get_git
from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.main import app
from ontokit.services.compare_service import compare_cache

PROJECT_ID = UUID("12345678-1234-5678-1234-567812345678")
URL = f"/api/v1/projects/{PROJECT_ID}/compare"

ORIGINAL = b"""@prefix : <http://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
:Contract a owl:Class ; rdfs:label "Contract"@en .
:Party a owl:Class ; rdfs:label "Party"@en .
"""

DRAFT = b"""@prefix : <http://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
:Contract a owl:Class ; rdfs:label "Contract"@en ; rdfs:label "Contrato"@es .
:Party a owl:Class ; rdfs:label "Party"@en ; rdfs:label "Parte"@es ;
    rdfs:seeAlso :Contract .
:Lease a owl:Class ; rdfs:label "Lease"@en ; rdfs:subClassOf :Contract .
"""


@pytest.fixture
def git(tmp_path: Path) -> Iterator[BareGitRepositoryService]:
    service = BareGitRepositoryService(base_path=str(tmp_path))
    service.initialize_repository(
        project_id=PROJECT_ID,
        ontology_content=ORIGINAL,
        filename="ontology.ttl",
        author_name="Test User",
        author_email="test@example.com",
        project_name="Compare",
    )
    service.create_branch(PROJECT_ID, "draft", "main")
    service.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=DRAFT,
        filename="ontology.ttl",
        message="AI enrichment",
        branch_name="draft",
    )
    app.dependency_overrides[get_git] = lambda: service
    compare_cache.clear()
    yield service
    compare_cache.clear()


@pytest.fixture
def project_service() -> Iterator[MagicMock]:
    project = MagicMock()
    project.source_file_path = f"projects/{PROJECT_ID}/ontology.ttl"
    project.git_ontology_path = "ontology.ttl"
    project.user_role = "editor"
    service = MagicMock()
    service.get = AsyncMock(return_value=project)
    with patch("ontokit.api.routes.compare.get_project_service", return_value=service):
        yield service


@pytest.fixture
def origins() -> Iterator[AsyncMock]:
    resolve = AsyncMock(return_value={})
    with patch("ontokit.services.statement_origin_service.AIOriginService") as cls:
        cls.return_value.resolve = resolve
        yield resolve


@pytest.mark.usefixtures("project_service")
class TestCompareRoute:
    def test_lists_changes_between_branches(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,
        origins: AsyncMock,
    ) -> None:
        client, _ = authed_client
        response = client.get(URL, params={"base": "main", "head": "draft"})
        assert response.status_code == 200, response.text
        data = response.json()
        repo = git.get_repository(PROJECT_ID)
        assert data["base_sha"] == repo.get_branch_commit_hash("main")
        assert data["head_sha"] == repo.get_branch_commit_hash("draft")
        assert data["summary"]["by_change_type"] == {
            "edge_added": 1,
            "entity_added": 1,
            "label_added": 3,
            "parent_added": 1,
        }
        assert data["summary"]["by_language"] == {"en": 1, "es": 2}
        assert data["summary"]["entities_changed"] == 3
        assert data["total"] == 6
        # Grouped by entity label: Contract, Lease, Party.
        assert [i["entity"]["label"] for i in data["items"]] == [
            "Contract",
            "Lease",
            "Lease",
            "Lease",
            "Party",
            "Party",
        ]
        lease = data["items"][1]
        assert lease["change_type"] == "entity_added"
        assert {i["depends_on"] for i in data["items"][2:4]} == {lease["change_id"]}
        origins.assert_awaited_once()
        assert set(origins.await_args.args[1]) == {"http://example.org/onto#Lease"}

    def test_change_ids_repeat_across_calls_and_commit_refs(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,
        origins: AsyncMock,  # noqa: ARG002
    ) -> None:
        client, _ = authed_client
        first = client.get(URL, params={"base": "main", "head": "draft"}).json()
        compare_cache.clear()
        repo = git.get_repository(PROJECT_ID)
        by_sha = client.get(
            URL,
            params={
                "base": repo.get_branch_commit_hash("main"),
                "head": repo.get_branch_commit_hash("draft"),
            },
        ).json()
        assert [i["change_id"] for i in first["items"]] == [i["change_id"] for i in by_sha["items"]]

    def test_origin_from_ledger_and_filter(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,  # noqa: ARG002
        origins: AsyncMock,
    ) -> None:
        origins.return_value = {
            "http://example.org/onto#Lease": {"origin": "ai", "batch_id": "b-9", "model": "m"}
        }
        client, _ = authed_client
        data = client.get(URL, params={"base": "main", "head": "draft", "origin": "ai"}).json()
        assert data["total"] == 3
        assert {(i["origin"], i["batch_id"]) for i in data["items"]} == {("ai", "b-9")}
        assert data["summary"]["by_origin"] == {"ai": 3, "human": 3}

    def test_paging_and_stale_cursor(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,
        origins: AsyncMock,  # noqa: ARG002
    ) -> None:
        client, _ = authed_client
        params = {"base": "main", "head": "draft", "limit": "4"}
        first = client.get(URL, params=params).json()
        assert len(first["items"]) == 4
        second = client.get(URL, params={**params, "cursor": first["next_cursor"]}).json()
        assert len(second["items"]) == 2
        assert second["next_cursor"] is None

        git.commit_changes(
            project_id=PROJECT_ID,
            ontology_content=DRAFT + b':Party rdfs:comment "moved" .\n',
            filename="ontology.ttl",
            message="Head moves",
            branch_name="draft",
        )
        stale = client.get(URL, params={**params, "cursor": first["next_cursor"]})
        assert stale.status_code == 409

    def test_language_and_change_type_filters(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,  # noqa: ARG002
        origins: AsyncMock,  # noqa: ARG002
    ) -> None:
        client, _ = authed_client
        data = client.get(
            URL,
            params={
                "base": "main",
                "head": "draft",
                "change_type": "label_added",
                "language": "ES",
            },
        ).json()
        assert data["total"] == 2
        assert {i["after"]["value"] for i in data["items"]} == {"Contrato", "Parte"}

    @pytest.mark.parametrize(
        ("params", "code"),
        [
            ({"base": "main", "head": "nope"}, 404),
            ({"base": "main", "head": "draft", "change_type": "bogus"}, 422),
            ({"base": "main", "head": "draft", "limit": "501"}, 422),
            ({"base": "main", "head": "draft", "cursor": "garbage"}, 422),
            ({"base": "main"}, 422),
        ],
    )
    def test_rejects_bad_requests(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,  # noqa: ARG002
        origins: AsyncMock,  # noqa: ARG002
        params: dict[str, str],
        code: int,
    ) -> None:
        client, _ = authed_client
        assert client.get(URL, params=params).status_code == code

    def test_oversized_comparison_answers_413(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,  # noqa: ARG002
        origins: AsyncMock,  # noqa: ARG002
    ) -> None:
        client, _ = authed_client
        with patch("ontokit.api.routes.compare.MAX_COMPARE_CHANGES", 2):
            response = client.get(URL, params={"base": "main", "head": "draft"})
        assert response.status_code == 413

    def test_access_check_runs_first(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,  # noqa: ARG002
        project_service: MagicMock,
    ) -> None:
        from fastapi import HTTPException

        project_service.get.side_effect = HTTPException(status_code=403, detail="no")
        client, _ = authed_client
        assert client.get(URL, params={"base": "main", "head": "draft"}).status_code == 403


def test_compare_refuses_a_context_capable_format() -> None:
    from ontokit.api.routes.compare import parse_review_graph

    with pytest.raises(ValueError, match="Unsupported file format"):
        parse_review_graph(b'{"@id":"urn:contract","urn:label":"Contract"}', "ontology.jsonld")


def test_compare_rejects_oversized_source_before_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    from ontokit.api.routes import compare

    monkeypatch.setattr(compare, "MAX_REVIEW_SOURCE_BYTES", 8, raising=False)
    with pytest.raises(compare.CompareTooLarge, match="source file"):
        compare.parse_review_graph(b"not valid RDF", "ontology.ttl")


@pytest.mark.usefixtures("project_service")
def test_compare_rejects_a_page_that_exceeds_the_byte_ceiling(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,  # noqa: ARG001
    origins: AsyncMock,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ontokit.api.routes import compare

    monkeypatch.setattr(compare, "MAX_COMPARE_RESPONSE_BYTES", 64, raising=False)
    client, _ = authed_client
    response = client.get(URL, params={"base": "main", "head": "draft", "limit": 1})
    assert response.status_code == 413


def test_comparing_head_does_not_repair_repository_refs(git: BareGitRepositoryService) -> None:
    from ontokit.api.routes.compare import _resolve

    repo = git.get_repository(PROJECT_ID)
    repo.repo.set_head("refs/heads/missing")
    base, _, is_base_branch, is_head_branch = _resolve(git, PROJECT_ID, "HEAD", "draft")
    assert not is_base_branch and is_head_branch
    assert base == repo.get_branch_commit_hash("main")
    assert repo.repo.references["HEAD"].target == "refs/heads/missing"


@pytest.mark.usefixtures("project_service", "git", "origins")
def test_entity_and_subtree_filters_bind_cursors(
    authed_client: tuple[TestClient, AsyncMock],
) -> None:
    client, _ = authed_client
    ns = "http://example.org/onto#"
    params = {"base": "main", "head": "draft"}
    scoped = client.get(URL, params={**params, "subtree": ns + "Contract", "limit": 1})
    assert scoped.status_code == 200
    assert scoped.json()["total"] == 4
    cursor = scoped.json()["next_cursor"]
    assert (
        client.get(URL, params={**params, "subtree": ns + "Party", "cursor": cursor}).status_code
        == 409
    )
    assert client.get(URL, params={**params, "subtree": ns + "Unknown"}).json()["total"] == 0
    entities = [ns + name for name in ("Contract", "Lease", "Unknown")]
    scoped = client.get(URL, params={**params, "entity": entities})
    assert scoped.status_code == 200
    assert {item["entity"]["iri"] for item in scoped.json()["items"]} == set(entities[:2])
    assert client.get(URL, params={**params, "entity": [ns + "A"] * 51}).status_code == 422


@pytest.mark.usefixtures("project_service", "git", "origins")
def test_subtree_filter_survives_warm_page_snapshot(
    authed_client: tuple[TestClient, AsyncMock],
) -> None:
    client, db = authed_client
    db.get_bind.return_value.dialect.name = "postgresql"
    params = {"base": "main", "head": "draft", "subtree": "http://example.org/onto#Contract"}
    with (
        patch("ontokit.api.routes.compare.CompareDecisionService.ledger_revision", return_value=1),
        patch(
            "ontokit.api.routes.compare.CompareDecisionService.apply_states",
            side_effect=lambda items, *_: items,
        ),
    ):
        first = client.get(URL, params=params)
        assert first.status_code == 200, first.text
        assert first.json()["total"] == 4
        with patch("ontokit.api.routes.compare._compute", side_effect=AssertionError("cache miss")):
            second = client.get(URL, params=params)
        assert second.status_code == 200, second.text
        assert second.json() == first.json()


@pytest.mark.usefixtures("project_service", "git", "origins")
def test_draft_intake_cache_serves_subtree_without_recomputing(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    project_service: MagicMock,
) -> None:
    from ontokit.api.routes.drafts import get_git as get_draft_git

    # Free the draft/ prefix used by intake in this disposable repository.
    git.delete_branch(PROJECT_ID, "draft", True)
    app.dependency_overrides[get_draft_git] = lambda: git
    client, _ = authed_client
    with (
        patch("ontokit.api.routes.drafts.get_project_service", return_value=project_service),
        patch("ontokit.api.routes.drafts._check_rate"),
        patch("ontokit.api.routes.drafts.enqueue_change_history"),
        patch("ontokit.api.routes.drafts.StatementOriginService.record", return_value=6),
    ):
        intake = client.post(
            URL.removesuffix("/compare") + "/drafts",
            files={"file": ("draft.ttl", DRAFT, "text/turtle")},
            data={"base": "main"},
        )
    assert intake.status_code == 201, intake.text
    with patch(
        "ontokit.api.routes.compare.compare_graphs", side_effect=AssertionError("cache miss")
    ):
        response = client.get(
            URL,
            params={
                "base": "main",
                "head": intake.json()["branch"],
                "subtree": "http://example.org/onto#Contract",
            },
        )
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 4


@pytest.mark.usefixtures("project_service", "origins")
def test_review_tree_locate_and_next_routes(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
) -> None:
    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=DRAFT + b":Lease rdfs:subClassOf :Party .",
        filename="ontology.ttl",
        message="Lease has two parents",
        branch_name="draft",
    )
    client, _ = authed_client
    params = {"base": "main", "head": "draft"}
    ns = "http://example.org/onto#"
    roots = client.get(f"{URL}/tree", params={**params, "entity": ns + "Lease"})
    assert roots.status_code == 200, roots.text
    assert roots.json()["parent"] is None
    assert [node["counts"]["matching"] for node in roots.json()["nodes"]] == [4, 4]
    assert roots.json()["unplaced"] == {"matching": 0, "undecided": 0}
    level = client.get(f"{URL}/tree", params={**params, "parent": ns + "Contract"})
    assert level.status_code == 200, level.text
    assert level.json()["nodes"][0]["status"] == "added"
    assert "unplaced" not in level.json()
    located = client.get(f"{URL}/locate", params={**params, "entity": ns + "Lease"})
    assert located.status_code == 200, located.text
    assert located.json()["paths"] == [
        [ns + "Contract", ns + "Lease"],
        [ns + "Party", ns + "Lease"],
    ]
    assert (
        client.get(f"{URL}/locate", params={**params, "entity": ns + "Unknown"}).status_code == 404
    )
    assert client.get(f"{URL}/tree", params={**params, "parent": ns + "Unknown"}).status_code == 404
    first = client.get(
        f"{URL}/next", params={**params, "subtree": ns + "Contract", "language": "ES"}
    )
    assert first.status_code == 200, first.text
    assert first.json()["path"] == [ns + "Contract"]
    assert first.json()["change"]["after"]["value"] == "Contrato"
    last = client.get(
        f"{URL}/next",
        params={
            **params,
            "subtree": ns + "Contract",
            "language": "ES",
            "after": first.json()["change"]["change_id"],
        },
    )
    assert last.json() == {"change": None, "path": []}


@pytest.mark.usefixtures("project_service", "git", "origins")
def test_review_tree_counts_follow_the_compare_ledger_revision(
    authed_client: tuple[TestClient, AsyncMock],
) -> None:
    from dataclasses import replace

    from ontokit.services.compare_service import CompareItem, DecisionMark

    client, db = authed_client
    db.get_bind.return_value.dialect.name = "postgresql"
    revision = 1

    def apply_states(items: list[CompareItem], *_refs: object) -> list[CompareItem]:
        if revision == 1:
            return items
        return [
            replace(
                item,
                decision=DecisionMark(
                    "accepted" if item.change_type == "entity_added" else "rejected"
                ),
                origin="ai_edited" if item.change_type == "label_added" else item.origin,
            )
            for item in items
        ]

    params = {"base": "main", "head": "draft", "entity": "http://example.org/onto#Lease"}
    with (
        patch(
            "ontokit.api.routes.compare.CompareDecisionService.ledger_revision",
            side_effect=lambda *_: revision,
        ),
        patch(
            "ontokit.api.routes.compare.CompareDecisionService.apply_states",
            side_effect=apply_states,
        ) as overlay,
    ):
        first = client.get(f"{URL}/tree", params=params)
        assert first.status_code == 200, first.text
        assert first.json()["nodes"][0]["counts"]["undecided"] == 3
        child_level = client.get(
            f"{URL}/tree", params={**params, "parent": "http://example.org/onto#Contract"}
        )
        assert child_level.json()["nodes"][0]["counts"]["self_undecided"] == 3
        overlay.assert_awaited_once()

        revision = 2
        updated = client.get(f"{URL}/tree", params=params)
        assert updated.status_code == 200, updated.text
        counts = updated.json()["nodes"][0]["counts"]
        assert counts == {
            "matching": 3,
            "undecided": 0,
            "accepted": 1,
            "rejected": 2,
            "ai": 1,
            "self_matching": 0,
            "self_undecided": 0,
            "self_accepted": 0,
            "self_rejected": 0,
            "self_ai": 0,
            "needs_parent": 1,
            "self_needs_parent": 0,
        }
        assert overlay.await_count == 2


@pytest.mark.usefixtures("project_service", "origins")
def test_compare_cursor_is_bound_to_named_refs_even_when_the_shas_match(
    authed_client: tuple[TestClient, AsyncMock], git: BareGitRepositoryService
) -> None:
    client, _ = authed_client
    git.create_branch(PROJECT_ID, "other-draft", "draft")
    params = {"base": "main", "head": "draft", "limit": 1}
    page = client.get(URL, params=params)
    assert page.status_code == 200, page.text
    cursor = page.json()["next_cursor"]
    assert cursor is not None
    replay = client.get(URL, params={**params, "head": "other-draft", "cursor": cursor})
    assert replay.status_code == 409, replay.text
