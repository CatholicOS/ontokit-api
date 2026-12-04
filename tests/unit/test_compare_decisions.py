"""Tests for per-change compare decisions: storage, merge, and routes."""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ontokit.api.routes.compare import get_git
from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.main import app
from ontokit.models import CompareDecision
from ontokit.services.compare_service import compare_cache

PROJECT_ID = UUID("12345678-1234-5678-1234-567812345678")
COMPARE = f"/api/v1/projects/{PROJECT_ID}/compare"
DECISIONS = f"{COMPARE}/decisions"

ORIGINAL = b"""@prefix : <http://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
:Contract a owl:Class ; rdfs:label "Contract"@en .
:Party a owl:Class ; rdfs:label "Party"@en .
"""
DRAFT = b"""@prefix : <http://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
:Contract a owl:Class ; rdfs:label "Contract"@en ; rdfs:label "Contrato"@es ;
    rdfs:label "Contrat"@fr .
:Party a owl:Class ; rdfs:label "Party"@en ; rdfs:label "Parte"@es ; rdfs:seeAlso :Contract .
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
        project_name="Decisions",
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
def project() -> Iterator[MagicMock]:
    project = MagicMock()
    project.source_file_path = f"projects/{PROJECT_ID}/ontology.ttl"
    project.git_ontology_path = "ontology.ttl"
    project.user_role = "editor"
    service = MagicMock()
    service.get = AsyncMock(return_value=project)
    with (
        patch("ontokit.api.routes.compare.get_project_service", return_value=service),
        patch("ontokit.services.statement_origin_service.AIOriginService") as origins,
    ):
        origins.return_value.resolve = AsyncMock(return_value={})
        yield project


@pytest.fixture
def store(authed_client: tuple[TestClient, AsyncMock]) -> Iterator[Session]:
    """Back the mocked request session with SQLite for the decisions table."""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    CompareDecision.__table__.create(engine)  # type: ignore[attr-defined]
    _, mock_session = authed_client
    with Session(engine) as db:

        def scalars(statement, *args, **kwargs):  # type: ignore[no-untyped-def]
            # Only the decisions table lives in this store; ledger lookups find nothing.
            froms = [f.name for f in statement.get_final_froms() if hasattr(f, "name")]
            if "compare_decisions" not in froms:
                return []
            return db.scalars(statement, *args, **kwargs)

        mock_session.execute.side_effect = db.execute
        mock_session.scalars = AsyncMock(side_effect=scalars)
        mock_session.get_bind = MagicMock(return_value=db.get_bind())
        mock_session.commit.side_effect = db.commit
        mock_session.rollback.side_effect = db.rollback
        yield db
    engine.dispose()


def _listing(client: TestClient, **params: str) -> dict:  # type: ignore[type-arg]
    response = client.get(COMPARE, params={"base": "main", "head": "draft", **params})
    assert response.status_code == 200, response.text
    return response.json()


def _target(listing: dict) -> dict:  # type: ignore[type-arg]
    return {
        "base": "main",
        "head": "draft",
        "base_sha": listing["base_sha"],
        "head_sha": listing["head_sha"],
    }


def _item(listing: dict, language: str) -> dict:  # type: ignore[type-arg]
    return next(
        i
        for i in listing["items"]
        if i["language"] == language and i["entity"]["label"] == "Contract"
    )


@pytest.mark.usefixtures("project", "git", "store")
class TestDecisionRoutes:
    def test_marks_survive_and_merge_into_compare(
        self,
        authed_client: tuple[TestClient, AsyncMock],
    ) -> None:
        client, _ = authed_client
        listing = _listing(client)
        assert listing["summary"]["by_decision"] == {"undecided": 4}
        spanish, french = _item(listing, "es"), _item(listing, "fr")

        response = client.put(
            DECISIONS,
            json={
                **_target(listing),
                "decisions": [
                    {"change_id": spanish["change_id"], "decision": "accepted"},
                    {
                        "change_id": french["change_id"],
                        "decision": "accepted",
                        "edited_value": "Contrat juridique",
                        "comment": "More precise",
                    },
                ],
            },
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"updated": 2}

        compare_cache.clear()
        again = _listing(client)
        assert again["summary"]["by_decision"] == {"accepted": 2, "undecided": 2}
        fr = _item(again, "fr")["decision"]
        assert fr["decision"] == "accepted" and fr["stale"] is False
        assert fr["edited_value"] == {
            "kind": "literal",
            "value": "Contrat juridique",
            "language": "fr",
            "datatype": None,
        }
        assert fr["comment"] == "More precise"
        assert fr["user_id"] == "test-user-id"
        undecided = _listing(client, decision="undecided")
        assert undecided["total"] == 2

    def test_repeat_put_overwrites(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        store: Session,
    ) -> None:
        client, _ = authed_client
        listing = _listing(client)
        change = _item(listing, "es")["change_id"]
        for decision in ("accepted", "rejected"):
            body = {**_target(listing), "decisions": [{"change_id": change, "decision": decision}]}
            assert client.put(DECISIONS, json=body).status_code == 200
        rows = list(store.scalars(select(CompareDecision)))
        assert [(r.change_id, r.decision) for r in rows] == [(change, "rejected")]

    def test_bulk_by_filter(
        self,
        authed_client: tuple[TestClient, AsyncMock],
    ) -> None:
        client, _ = authed_client
        listing = _listing(client)
        body = {
            **_target(listing),
            "filters": {"change_type": ["label_added"], "language": ["ES"]},
            "decision": "rejected",
            "comment": "Spanish needs a native reviewer",
        }
        response = client.post(f"{DECISIONS}/bulk", json=body)
        assert response.json() == {"updated": 2}
        rejected = _listing(client, decision="rejected")
        assert {i["after"]["value"] for i in rejected["items"]} == {"Contrato", "Parte"}

        nothing = {**body, "filters": {"change_type": ["entity_removed"]}}
        assert client.post(f"{DECISIONS}/bulk", json=nothing).json() == {"updated": 0}

    def test_moved_head_refuses_new_marks_and_flags_old_ones(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,
    ) -> None:
        client, _ = authed_client
        listing = _listing(client)
        spanish = _item(listing, "es")["change_id"]
        seealso = next(i for i in listing["items"] if i["change_type"] == "edge_added")
        body = {
            **_target(listing),
            "decisions": [
                {"change_id": spanish, "decision": "accepted"},
                {"change_id": seealso["change_id"], "decision": "rejected"},
            ],
        }
        assert client.put(DECISIONS, json=body).status_code == 200

        git.commit_changes(
            project_id=PROJECT_ID,
            ontology_content=DRAFT.replace(b" ; rdfs:seeAlso :Contract", b""),
            filename="ontology.ttl",
            message="Drop the edge",
            branch_name="draft",
        )
        stale = client.put(DECISIONS, json=body)
        assert stale.status_code == 409
        assert stale.json()["detail"]["head_sha"] != listing["head_sha"]

        stored = client.get(DECISIONS, params={"base": "main", "head": "draft"}).json()
        flags = {i["change_id"]: (i["stale"], i["orphaned"]) for i in stored["items"]}
        assert flags == {spanish: (True, False), seealso["change_id"]: (True, True)}
        carried = _item(_listing(client), "es")["decision"]
        assert carried["decision"] == "accepted" and carried["stale"] is True

    def test_unknown_change_and_bad_edits_store_nothing(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        store: Session,
    ) -> None:
        client, _ = authed_client
        listing = _listing(client)
        edge = next(i for i in listing["items"] if i["change_type"] == "edge_added")
        cases = [
            [{"change_id": "0" * 32, "decision": "accepted"}],
            [{"change_id": edge["change_id"], "decision": "accepted", "edited_value": "x"}],
            [
                {
                    "change_id": _item(listing, "es")["change_id"],
                    "decision": "rejected",
                    "edited_value": "x",
                }
            ],
        ]
        for decisions in cases:
            response = client.put(DECISIONS, json={**_target(listing), "decisions": decisions})
            assert response.status_code == 422, decisions
        assert list(store.scalars(select(CompareDecision))) == []

    def test_viewers_cannot_decide(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        store: Session,
        project: MagicMock,
    ) -> None:
        client, _ = authed_client
        listing = _listing(client)
        project.user_role = "viewer"
        body = {
            **_target(listing),
            "decisions": [{"change_id": _item(listing, "es")["change_id"], "decision": "accepted"}],
        }
        assert client.put(DECISIONS, json=body).status_code == 403
        assert list(store.scalars(select(CompareDecision))) == []


MIGRATION = (
    Path(__file__).parents[2] / "alembic" / "versions" / "d1e2c3i4s5n6_add_compare_decisions.py"
)


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("compare_decisions_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_matches_the_model_and_downgrades() -> None:
    module = _load_migration()
    assert (module.revision, module.down_revision) == ("d1e2c3i4s5n6", "c0m1p2a3r4e5")
    module.op = fake_op = MagicMock()
    module.upgrade()
    (create,) = fake_op.create_table.call_args_list
    assert create.args[0] == "compare_decisions"
    columns = {c.name for c in create.args[1:] if hasattr(c, "nullable")}
    assert columns == set(CompareDecision.__table__.columns.keys())
    constraints = {c.name for c in create.args[1:] if not hasattr(c, "nullable")}
    assert constraints == {"uq_compare_decisions_change", "ck_compare_decisions_decision"}

    module.op = fake_op = MagicMock()
    module.downgrade()
    fake_op.drop_table.assert_called_once_with("compare_decisions")
