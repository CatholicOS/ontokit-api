"""Tests for per-change compare decisions: storage, merge, and routes."""

from __future__ import annotations

import importlib.util
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import UUID

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import Select, create_engine, inspect, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ontokit.api.routes.compare import get_git
from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.main import app
from ontokit.models import CompareDecision
from ontokit.models.branch_metadata import BranchMetadata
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

        def execute(statement, *args, **kwargs):  # type: ignore[no-untyped-def]
            if isinstance(statement, Select):
                froms = {f.name for f in statement.get_final_froms() if hasattr(f, "name")}
                if "ai_proposed_statements" in froms:
                    return []
            return db.execute(statement, *args, **kwargs)

        mock_session.execute.side_effect = execute
        mock_session.scalars = AsyncMock(side_effect=scalars)
        mock_session.get_bind = MagicMock(return_value=db.get_bind())
        mock_session.commit.side_effect = db.commit
        mock_session.rollback.side_effect = db.rollback
        with patch("ontokit.api.routes.compare.branch_write_locks", _no_lock):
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
        assert response.json() == {"updated": 2, "closure_applied": 0}

        compare_cache.clear()
        again = _listing(client)
        assert again["summary"]["by_decision"] == {"accepted": 2, "undecided": 2}
        fr = _item(again, "fr")["decision"]
        assert fr["decision"] == "accepted" and fr["state"] == "current"
        assert "stale" not in fr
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
        assert response.json() == {"updated": 2, "closure_applied": 0}
        rejected = _listing(client, decision="rejected")
        assert {i["after"]["value"] for i in rejected["items"]} == {"Contrato", "Parte"}

        nothing = {**body, "filters": {"change_type": ["entity_removed"]}}
        assert client.post(f"{DECISIONS}/bulk", json=nothing).json() == {
            "updated": 0,
            "closure_applied": 0,
        }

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
        flags = {i["change_id"]: (i["state"], i["orphaned"]) for i in stored["items"]}
        assert flags == {spanish: ("current", False), seealso["change_id"]: ("stale", True)}
        carried = _item(_listing(client), "es")["decision"]
        assert carried["decision"] == "accepted" and carried["state"] == "current"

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
    assert columns | {"dependency_fingerprint", "superseded_by"} == set(
        CompareDecision.__table__.columns.keys()
    )
    constraints = {c.name for c in create.args[1:] if not hasattr(c, "nullable")}
    assert constraints == {"uq_compare_decisions_change", "ck_compare_decisions_decision"}

    module.op = fake_op = MagicMock()
    module.downgrade()
    fake_op.drop_table.assert_called_once_with("compare_decisions")


def test_state_migration_matches_the_model_and_downgrades() -> None:
    (path,) = MIGRATION.parent.glob("*_add_compare_decision_state.py")
    spec = importlib.util.spec_from_file_location("compare_decision_state_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.down_revision == "b3d5f7a9c1e3"

    engine = create_engine("sqlite://")
    with (
        engine.begin() as connection,
        Operations.context(MigrationContext.configure(connection)),
    ):
        original = _load_migration()
        # The original migration sets a PostgreSQL-only lock timeout.
        with patch.object(original.op, "execute"):
            original.upgrade()
        before = {c["name"] for c in inspect(connection).get_columns("compare_decisions")}
        module.upgrade()
        migrated = {c["name"]: c for c in inspect(connection).get_columns("compare_decisions")}
        model = CompareDecision.__table__.columns
        assert set(migrated) == set(model.keys())
        for name in set(migrated) - before:
            assert migrated[name]["nullable"] == model[name].nullable
            assert str(migrated[name]["type"]) == str(model[name].type)
        module.downgrade()
        assert {c["name"] for c in inspect(connection).get_columns("compare_decisions")} == before
    engine.dispose()


APPLY = f"{COMPARE}/apply"


@asynccontextmanager
async def _no_lock(*_args: object) -> AsyncIterator[None]:
    yield


@pytest.fixture
def pull_requests() -> Iterator[AsyncMock]:
    async def claim(_project_id, request, _user, **_kwargs):  # type: ignore[no-untyped-def]
        return (
            MagicMock(pr_number=12, id=UUID(int=7), source_branch=request.source_branch),
            MagicMock(),
        )

    create = AsyncMock(side_effect=claim)
    with (
        patch("ontokit.api.routes.compare.get_pull_request_service") as factory,
        patch("ontokit.api.routes.compare.pull_request_write_locks", _no_lock),
    ):
        factory.return_value._claim_pull_request_already_locked = create
        factory.return_value._finalize_created_pull_request = AsyncMock()
        yield create


def _decide(client: TestClient, listing: dict, decisions: list[dict]) -> None:  # type: ignore[type-arg]
    response = client.put(DECISIONS, json={**_target(listing), "decisions": decisions})
    assert response.status_code == 200, response.text


@pytest.mark.usefixtures("project", "store")
class TestApplyRoute:
    def test_pull_request_holds_only_accepted_changes(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,
        pull_requests: AsyncMock,
    ) -> None:
        client, session = authed_client
        session.add = Mock()
        listing = _listing(client)
        spanish, french = _item(listing, "es"), _item(listing, "fr")
        edge = next(i for i in listing["items"] if i["change_type"] == "edge_added")
        _decide(
            client,
            listing,
            [
                {"change_id": spanish["change_id"], "decision": "accepted"},
                {
                    "change_id": french["change_id"],
                    "decision": "accepted",
                    "edited_value": "Contrat juridique",
                },
                {"change_id": edge["change_id"], "decision": "rejected"},
            ],
        )

        response = client.post(APPLY, json=_target(listing))
        assert response.status_code == 201, response.text
        data = response.json()
        assert data["applied"] == 2
        assert data["pull_request_number"] == 12
        assert data["branch"].startswith("review/draft-")

        created = pull_requests.await_args.args[1]
        assert (created.source_branch, created.target_branch) == (data["branch"], "main")
        assert "2 accepted changes" in created.description

        compare_cache.clear()
        review = client.get(COMPARE, params={"base": "main", "head": data["branch"]}).json()
        values = sorted((i["language"], i["after"]["value"]) for i in review["items"])
        assert values == [("es", "Contrato"), ("fr", "Contrat juridique")]
        repo = git.get_repository(PROJECT_ID)
        assert repo.get_branch_commit_hash(data["branch"]) == data["commit_sha"]
        owners = [
            call.args[0]
            for call in session.add.call_args_list
            if isinstance(call.args[0], BranchMetadata)
        ]
        assert [(o.project_id, o.branch_name, o.created_by_id) for o in owners] == [
            (PROJECT_ID, data["branch"], "test-user-id")
        ]

    def test_oversized_result_is_refused_before_any_branch(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,
        pull_requests: AsyncMock,
    ) -> None:
        client, _ = authed_client
        listing = _listing(client)
        _decide(
            client,
            listing,
            [{"change_id": _item(listing, "es")["change_id"], "decision": "accepted"}],
        )
        with patch("ontokit.api.routes.compare.MAX_REVIEW_RESULT_BYTES", 10):
            response = client.post(APPLY, json=_target(listing))
        assert response.status_code == 413, response.text
        pull_requests.assert_not_awaited()
        assert [b.name for b in git.list_branches(PROJECT_ID)] == ["draft", "main"]

    def test_nothing_accepted(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,
        pull_requests: AsyncMock,
    ) -> None:
        client, _ = authed_client
        listing = _listing(client)
        assert client.post(APPLY, json=_target(listing)).status_code == 422
        pull_requests.assert_not_awaited()
        assert [b.name for b in git.list_branches(PROJECT_ID)] == ["draft", "main"]

    def test_moved_head_is_refused(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,
        pull_requests: AsyncMock,
    ) -> None:
        client, _ = authed_client
        listing = _listing(client)
        _decide(
            client,
            listing,
            [{"change_id": _item(listing, "es")["change_id"], "decision": "accepted"}],
        )
        git.commit_changes(
            project_id=PROJECT_ID,
            ontology_content=DRAFT + b':Party rdfs:comment "late" .\n',
            filename="ontology.ttl",
            message="Head moves",
            branch_name="draft",
        )
        assert client.post(APPLY, json=_target(listing)).status_code == 409
        pull_requests.assert_not_awaited()

    def test_pull_request_failure_removes_the_branch(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,
        pull_requests: AsyncMock,
    ) -> None:
        from fastapi import HTTPException

        pull_requests.side_effect = HTTPException(status_code=403, detail="no")
        client, _ = authed_client
        listing = _listing(client)
        _decide(
            client,
            listing,
            [{"change_id": _item(listing, "es")["change_id"], "decision": "accepted"}],
        )
        assert client.post(APPLY, json=_target(listing)).status_code == 403
        assert [b.name for b in git.list_branches(PROJECT_ID)] == ["draft", "main"]


NEW_ENTITY_DRAFT = ORIGINAL + (
    b':Lease a owl:Class ; rdfs:subClassOf :Contract ; rdfs:label "Contrato"@es .\n'
)


@pytest.mark.usefixtures("project", "store")
def test_preview_and_bulk_accept_pull_in_the_new_entity(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    pull_requests: AsyncMock,
) -> None:
    git.create_branch(PROJECT_ID, "lease", "main")
    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=NEW_ENTITY_DRAFT,
        filename="ontology.ttl",
        message="New entity",
        branch_name="lease",
    )
    client, _ = authed_client
    listing = client.get(COMPARE, params={"base": "main", "head": "lease"}).json()
    label = next(i for i in listing["items"] if i["change_type"] == "label_added")
    target = {**_target(listing), "head": "lease"}
    body = {
        **target,
        "decision": "accepted",
        "filters": {
            "entity": [label["entity"]["iri"]],
            "change_type": ["label_added", "parent_added"],
        },
    }
    preview = client.post(f"{DECISIONS}/preview", json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["will_change"] == 3
    assert preview.json()["will_overwrite"] == 0
    assert [item["change_id"] for item in preview.json()["closure"]] == [label["depends_on"]]
    assert client.get(DECISIONS, params={"base": "main", "head": "lease"}).json()["items"] == []
    bulk = client.post(f"{DECISIONS}/bulk", json=body)
    assert bulk.json() == {"updated": 3, "closure_applied": 1}
    response = client.post(APPLY, json=target)
    assert response.status_code == 201, response.text
    assert response.json()["applied"] == 3
    pull_requests.assert_awaited_once()


@pytest.mark.parametrize("moved_branch", ["main", "draft"])
@pytest.mark.usefixtures("project", "store")
def test_apply_carries_unchanged_marks_after_either_ref_moves(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    pull_requests: AsyncMock,
    moved_branch: str,
) -> None:
    client, _ = authed_client
    first = _listing(client)
    change_id = _item(first, "es")["change_id"]
    _decide(client, first, [{"change_id": change_id, "decision": "accepted"}])

    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=(ORIGINAL if moved_branch == "main" else DRAFT)
        + b':Party rdfs:comment "New unrelated note" .',
        filename="ontology.ttl",
        message="Move a reviewed ref",
        branch_name=moved_branch,
    )
    current = _listing(client)
    assert client.post(APPLY, json=_target(first)).status_code == 409
    pull_requests.assert_not_awaited()
    assert _item(current, "es")["decision"]["state"] == "current"
    stored = client.get(DECISIONS, params={"base": "main", "head": "draft"}).json()["items"]
    assert stored[0]["state"] == "current"

    response = client.post(APPLY, json=_target(current))
    assert response.status_code == 201, response.text
    assert response.json()["applied"] == 1


@pytest.mark.usefixtures("project", "git", "store")
def test_decision_filter_cursor_rejects_changed_membership(
    authed_client: tuple[TestClient, AsyncMock],
) -> None:
    client, _ = authed_client
    snapshot = _listing(client, decision="undecided", limit="1")
    first = snapshot["items"][0]
    _decide(client, snapshot, [{"change_id": first["change_id"], "decision": "accepted"}])
    response = client.get(
        COMPARE,
        params={
            "base": "main",
            "head": "draft",
            "decision": "undecided",
            "cursor": snapshot["next_cursor"],
        },
    )
    assert response.status_code == 409


@pytest.mark.usefixtures("project", "store")
def test_apply_keeps_branch_after_pr_claim_if_finalization_fails(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
) -> None:
    from ontokit.services.pull_request_service import PullRequestService

    client, db = authed_client
    listing = _listing(client)
    _decide(
        client,
        listing,
        [{"change_id": _item(listing, "es")["change_id"], "decision": "accepted"}],
    )
    claimed = MagicMock(pr_number=12, id=UUID(int=7))
    project_row = MagicMock()
    service = PullRequestService(db)
    service._get_project = AsyncMock(return_value=project_row)
    service._require_pull_request_author = MagicMock()

    async def claim(*args, **_kwargs):  # type: ignore[no-untyped-def]
        request = args[1]
        assert request.source_branch in {branch.name for branch in git.list_branches(PROJECT_ID)}
        claimed.source_branch = request.source_branch
        return claimed, project_row

    claim_mock = AsyncMock(side_effect=claim)
    service._claim_pull_request_already_locked = claim_mock
    service._finalize_created_pull_request = AsyncMock(
        side_effect=RuntimeError("notification error")
    )
    with (
        patch("ontokit.api.routes.compare.get_pull_request_service", return_value=service),
        patch("ontokit.api.routes.compare.pull_request_write_locks", _no_lock),
        patch("ontokit.services.pull_request_service.pull_request_write_locks", _no_lock),
    ):
        response = TestClient(app, raise_server_exceptions=False).post(APPLY, json=_target(listing))

    claim_mock.assert_awaited_once()
    service._finalize_created_pull_request.assert_awaited_once()
    assert response.status_code == 201
    source = claim_mock.await_args.args[1].source_branch
    assert source in {branch.name for branch in git.list_branches(PROJECT_ID)}
    assert response.json()["pull_request_id"] == str(claimed.id)


@pytest.mark.usefixtures("project", "store")
def test_apply_refuses_base_that_moves_during_branch_build(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    pull_requests: AsyncMock,
) -> None:
    from ontokit.api.routes.compare import _build_review

    client, _ = authed_client
    listing = _listing(client)
    _decide(
        client,
        listing,
        [{"change_id": _item(listing, "es")["change_id"], "decision": "accepted"}],
    )

    def build(*args):  # type: ignore[no-untyped-def]
        content = _build_review(*args)
        git.commit_changes(
            project_id=PROJECT_ID,
            ontology_content=ORIGINAL + b':Party rdfs:comment "Concurrent change" .',
            filename="ontology.ttl",
            message="Move base",
            branch_name="main",
        )
        return content

    with patch("ontokit.api.routes.compare._build_review", side_effect=build):
        response = client.post(APPLY, json=_target(listing))

    assert response.status_code == 409
    pull_requests.assert_not_awaited()
    assert [b.name for b in git.list_branches(PROJECT_ID)] == ["draft", "main"]


@pytest.mark.usefixtures("project", "store")
def test_failed_review_creation_keeps_preexisting_branch(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    pull_requests: AsyncMock,
) -> None:
    existing = "review/draft-12345678"
    git.create_branch(PROJECT_ID, existing, "main")
    client, _ = authed_client
    listing = _listing(client)
    _decide(
        client,
        listing,
        [{"change_id": _item(listing, "es")["change_id"], "decision": "accepted"}],
    )
    with patch(
        "ontokit.api.routes.compare.uuid4",
        return_value=UUID("12345678-1234-5678-1234-567812345678"),
    ):
        response = client.post(APPLY, json=_target(listing))
    assert response.status_code == 503
    assert existing in {b.name for b in git.list_branches(PROJECT_ID)}
    pull_requests.assert_not_awaited()


@pytest.mark.parametrize(("method", "path"), [("PUT", DECISIONS), ("POST", f"{DECISIONS}/bulk")])
@pytest.mark.usefixtures("project", "store")
def test_decision_write_refuses_a_snapshot_that_moves_after_computation(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    store: Session,
    method: str,
    path: str,
) -> None:
    from ontokit.api.routes.compare import _compute

    client, _ = authed_client
    listing = _listing(client)
    if method == "PUT":
        change = _item(listing, "es")["change_id"]
        payload = {"decisions": [{"change_id": change, "decision": "accepted"}]}
    else:
        payload = {"filters": {"language": ["es"]}, "decision": "accepted"}

    def compute(*args):  # type: ignore[no-untyped-def]
        result = _compute(*args)
        git.commit_changes(
            project_id=PROJECT_ID,
            ontology_content=DRAFT + b':Party rdfs:comment "Added during review" .',
            filename="ontology.ttl",
            message="Move draft during comparison",
            branch_name="draft",
        )
        return result

    with patch("ontokit.api.routes.compare._compute", side_effect=compute):
        response = client.request(method, path, json={**_target(listing), **payload})

    assert response.status_code == 409
    assert list(store.scalars(select(CompareDecision))) == []


@pytest.mark.usefixtures("project", "store")
def test_apply_refuses_a_mark_rejected_during_materialization(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    pull_requests: AsyncMock,
) -> None:
    from ontokit.api.routes.compare import _build_review

    client, _ = authed_client
    listing = _listing(client)
    change = _item(listing, "es")["change_id"]
    _decide(client, listing, [{"change_id": change, "decision": "accepted"}])

    def build(*args):  # type: ignore[no-untyped-def]
        content = _build_review(*args)
        _decide(client, listing, [{"change_id": change, "decision": "rejected"}])
        return content

    with patch("ontokit.api.routes.compare._build_review", side_effect=build):
        response = client.post(APPLY, json=_target(listing))

    assert response.status_code == 409
    pull_requests.assert_not_awaited()
    assert [b.name for b in git.list_branches(PROJECT_ID)] == ["draft", "main"]


@pytest.mark.usefixtures("project", "git", "store")
def test_stored_decisions_can_be_paged_in_stable_id_order(
    authed_client: tuple[TestClient, AsyncMock],
) -> None:
    client, _ = authed_client
    listing = _listing(client)
    ids = sorted(i["change_id"] for i in listing["items"])
    _decide(client, listing, [{"change_id": i, "decision": "accepted"} for i in ids])
    params = {"base": "main", "head": "draft", "limit": 2}
    first = client.get(DECISIONS, params=params).json()
    assert [i["change_id"] for i in first["items"]] == ids[:2]
    second = client.get(DECISIONS, params={**params, "cursor": first["next_cursor"]}).json()
    assert [i["change_id"] for i in second["items"]] == ids[2:]
    assert second["next_cursor"] is None


@pytest.mark.usefixtures("project", "store")
def test_edits_reject_an_invalid_datatype_lexical_form(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    store: Session,
) -> None:
    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=DRAFT
        + b':Party :rating "2"^^<http://www.w3.org/2001/XMLSchema#integer> .',
        filename="ontology.ttl",
        message="Add an integer annotation",
        branch_name="draft",
    )
    client, _ = authed_client
    listing = _listing(client)
    item = next(i for i in listing["items"] if i["property"].endswith("#rating"))
    response = client.put(
        DECISIONS,
        json={
            **_target(listing),
            "decisions": [
                {"change_id": item["change_id"], "decision": "accepted", "edited_value": "unknown"}
            ],
        },
    )
    assert response.status_code == 422
    assert list(store.scalars(select(CompareDecision))) == []


@pytest.mark.usefixtures("project", "store")
def test_edge_depends_on_new_property_and_target_declarations(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    pull_requests: AsyncMock,
) -> None:
    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=DRAFT
        + b":Lease a owl:Class ; rdfs:subClassOf :Party . :related a owl:ObjectProperty . "
        b":Contract :related :Lease .",
        filename="ontology.ttl",
        message="Add a new relationship and its declarations",
        branch_name="draft",
    )
    client, _ = authed_client
    listing = _listing(client)
    edge = next(i for i in listing["items"] if i["property"].endswith("#related"))
    dependencies = {
        item["change_id"] for item in listing["items"] if item["change_type"] == "entity_added"
    }
    assert len(dependencies) == 2
    _decide(
        client,
        listing,
        [
            {"change_id": i["change_id"], "decision": "accepted"}
            for i in (edge, _change(listing, "Lease", "parent_added"))
        ],
    )
    response = client.post(APPLY, json=_target(listing))
    assert response.status_code == 201, response.text
    assert response.json()["applied"] == 4
    assert set(edge["depends_on_ids"]) == dependencies
    pull_requests.assert_awaited_once()


@pytest.mark.usefixtures("project", "git", "store")
def test_bulk_keeps_existing_marks_and_guards_confirmed_overwrites(
    authed_client: tuple[TestClient, AsyncMock],
) -> None:
    client, _ = authed_client
    listing = _listing(client)
    spanish, french = _item(listing, "es"), _item(listing, "fr")
    _decide(
        client,
        listing,
        [
            {"change_id": spanish["change_id"], "decision": "rejected"},
            {"change_id": french["change_id"], "decision": "accepted", "edited_value": "Titre"},
        ],
    )
    body = {**_target(listing), "decision": "accepted", "filters": {}}
    assert client.post(f"{DECISIONS}/preview", json=body).json()["will_change"] == 2
    assert client.post(f"{DECISIONS}/bulk", json=body).json()["updated"] == 2
    listing = _listing(client)
    assert _item(listing, "es")["decision"]["decision"] == "rejected"
    assert _item(listing, "fr")["decision"]["edited_value"]["value"] == "Titre"
    body.update(filters={"decision": ["accepted", "rejected"]}, overwrite=True)
    assert (
        client.post(f"{DECISIONS}/preview", json={**body, "decision": "rejected"}).json()[
            "will_overwrite"
        ]
        == 4
    )
    stale = client.post(f"{DECISIONS}/bulk", json={**body, "expected_count": 3})
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == {"code": "count_mismatch", "will_overwrite": 4}
    assert _listing(client)["items"] == listing["items"]
    cleared = client.post(
        f"{DECISIONS}/bulk", json={**body, "decision": "pending", "expected_count": 4}
    )
    assert cleared.json() == {"updated": 4, "closure_applied": 0}
    assert _listing(client, decision="undecided")["total"] == 4


@pytest.mark.usefixtures("project", "store")
def test_bulk_reject_reports_overridden_edit_and_all_dependents(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    pull_requests: AsyncMock,
) -> None:
    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=DRAFT + b':Lease a owl:Class ; rdfs:label "Lease"@en, "Location"@fr ; '
        b"rdfs:subClassOf :Contract . :Party rdfs:seeAlso :Lease .",
        filename="ontology.ttl",
        message="New class with four dependents",
        branch_name="draft",
    )
    client, _ = authed_client
    listing = _listing(client)
    declaration = next(i for i in listing["items"] if i["change_type"] == "entity_added")
    label = next(i for i in listing["items"] if i["language"] == "fr" and i["depends_on"])
    _decide(
        client,
        listing,
        [
            {"change_id": label["change_id"], "decision": "accepted", "edited_value": "Bail"},
            {
                "change_id": _change(listing, "Lease", "parent_added")["change_id"],
                "decision": "accepted",
            },
            {"change_id": _item(listing, "es")["change_id"], "decision": "accepted"},
        ],
    )
    _decide(client, listing, [{"change_id": declaration["change_id"], "decision": "pending"}])
    body = {
        **_target(listing),
        "decision": "rejected",
        "filters": {"entity": [declaration["entity"]["iri"]], "change_type": ["entity_added"]},
    }
    preview = client.post(f"{DECISIONS}/preview", json=body).json()
    assert preview["will_change"] == 4
    assert preview["will_overwrite"] == 2
    assert len(preview["closure"]) == 4
    assert {row["change_id"] for row in preview["overrides_acceptances"]} == {
        label["change_id"],
        _change(listing, "Lease", "parent_added")["change_id"],
    }
    assert client.post(f"{DECISIONS}/bulk", json=body).json() == {
        "updated": 4,
        "closure_applied": 3,
    }
    assert _listing(client, decision="rejected")["total"] == 4
    applied = client.post(APPLY, json=_target(listing))
    assert applied.status_code == 201, applied.text
    assert applied.json()["applied"] == 1
    pull_requests.assert_awaited_once()


@pytest.mark.usefixtures("project", "store")
def test_single_reject_and_dependency_reversal_are_atomic(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
) -> None:
    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=NEW_ENTITY_DRAFT,
        filename="ontology.ttl",
        message="New class",
        branch_name="draft",
    )
    client, _ = authed_client
    listing = _listing(client)
    label = next(item for item in listing["items"] if item["language"] == "es")
    declaration = label["depends_on"]
    target = _target(listing)
    reject = client.put(
        DECISIONS,
        json={
            **target,
            "decisions": [{"change_id": declaration, "decision": "rejected"}],
        },
    )
    assert reject.json() == {"updated": 3, "closure_applied": 2}
    preview = client.post(
        f"{DECISIONS}/preview",
        json={
            **target,
            "change_ids": [label["change_id"]],
            "decision": "accepted",
        },
    ).json()
    assert [row["change_id"] for row in preview["reverses_rejections"]] == [declaration]
    body = {
        **target,
        "decisions": [
            {"change_id": i["change_id"], "decision": "accepted"}
            for i in (label, _change(listing, "Lease", "parent_added"))
        ],
    }
    blocked = client.put(DECISIONS, json=body)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"]["code"] == "closure_rejected"
    assert _listing(client, decision="rejected")["total"] == 3
    assert client.put(DECISIONS, json={**body, "reverse_rejections": True}).json() == {
        "updated": 3,
        "closure_applied": 1,
    }
    assert _listing(client, decision="accepted")["total"] == 3


@pytest.mark.usefixtures("project", "store")
def test_preview_and_bulk_cover_640_scoped_changes_and_count_shared_entities(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
) -> None:
    common = ORIGINAL + b"".join(
        f":C{i} a owl:Class ; rdfs:subClassOf :Contract .\n".encode() for i in range(640)
    )
    common += b":C0 rdfs:subClassOf :Party ."
    added = b"".join(f':C{i} rdfs:label "Clase {i}"@es .\n'.encode() for i in range(640))
    for branch, content in (("main", common), ("draft", common + added)):
        git.commit_changes(
            project_id=PROJECT_ID,
            ontology_content=content,
            filename="ontology.ttl",
            message="Scoped labels",
            branch_name=branch,
        )
    client, _ = authed_client
    listing = _listing(client, limit="40")
    assert len(listing["items"]) == 40
    body = {
        **_target(listing),
        "decision": "accepted",
        "filters": {"subtree": "http://example.org/onto#Contract", "language": ["es"]},
    }
    preview = client.post(f"{DECISIONS}/preview", json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["will_change"] == 640
    assert preview.json()["multi_parent_entities"] == 1
    assert client.post(f"{DECISIONS}/bulk", json=body).json() == {
        "updated": 640,
        "closure_applied": 0,
    }
    assert _listing(client, decision="accepted")["total"] == 640


@pytest.mark.usefixtures("project", "store")
def test_partial_move_cannot_overwrite_via_bulk_or_enter_an_apply(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    store: Session,
    pull_requests: AsyncMock,
) -> None:
    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=ORIGINAL + b":Contract rdfs:subClassOf :Old . :New a owl:Class .",
        filename="ontology.ttl",
        message="Original hierarchy",
        branch_name="main",
    )
    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=DRAFT
        + b":Contract rdfs:subClassOf :New . :Old a owl:Class . :New a owl:Class .",
        filename="ontology.ttl",
        message="Move Contract",
        branch_name="draft",
    )
    client, _ = authed_client
    listing = _listing(client)
    added = next(item for item in listing["items"] if item["change_type"] == "parent_added")
    removed = next(item for item in listing["items"] if item["change_type"] == "parent_removed")
    french = _item(listing, "fr")
    _decide(
        client,
        listing,
        [{"change_id": item["change_id"], "decision": "accepted"} for item in (added, french)],
    )
    # Simulate a partial decision written by the legacy ledger.
    store.query(CompareDecision).filter_by(change_id=removed["change_id"]).delete()
    store.commit()
    body = {
        **_target(listing),
        "filters": {"change_type": ["parent_removed"]},
        "decision": "rejected",
    }
    preview = client.post(f"{DECISIONS}/preview", json=body).json()
    assert (preview["will_change"], preview["will_overwrite"]) == (2, 1)
    rejected = client.post(f"{DECISIONS}/bulk", json=body)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"] == {"code": "count_mismatch", "will_overwrite": 1}
    applied = client.post(APPLY, json=_target(listing))
    assert applied.status_code == 201, applied.text
    assert applied.json()["applied"] == 1
    assert applied.json()["left_out"]["dependency_left_out"] == 1
    pull_requests.assert_awaited_once()


@pytest.mark.usefixtures("project", "store")
def test_closure_rolls_back_earlier_chunks_when_a_later_write_fails(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    store: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.sql.dml import Insert

    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=NEW_ENTITY_DRAFT,
        filename="ontology.ttl",
        message="New class",
        branch_name="draft",
    )
    client, db = authed_client
    listing = _listing(client)
    label = next(item for item in listing["items"] if item["language"] == "es")
    execute = db.execute.side_effect
    writes = 0

    def fail_second_chunk(statement, *args, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal writes
        if isinstance(statement, Insert):
            writes += 1
            if writes == 2:
                raise RuntimeError("Second write failed")
        return execute(statement, *args, **kwargs)

    monkeypatch.setattr("ontokit.services.compare_decision_service._UPSERT_CHUNK", 1)
    db.execute.side_effect = fail_second_chunk
    response = client.put(
        DECISIONS,
        json={
            **_target(listing),
            "decisions": [
                {"change_id": i["change_id"], "decision": "accepted"}
                for i in (label, _change(listing, "Lease", "parent_added"))
            ],
        },
    )
    assert response.status_code == 500
    assert writes == 2
    assert list(store.scalars(select(CompareDecision))) == []


def test_compare_routes_check_project_access_before_resolving_refs_or_loading_marks(
    authed_client: tuple[TestClient, AsyncMock],
) -> None:
    from uuid import uuid4

    from ontokit.models.project import Project

    client, db = authed_client
    other = uuid4()
    path = f"/api/v1/projects/{other}/compare"
    private = Project(id=other, name="Private", owner_id="another-user", is_public=False)
    private.members = []
    params = {"base": "main", "head": "draft"}
    change_id = "a" * 32
    target = {**params, "base_sha": "b" * 40, "head_sha": "c" * 40}
    routes = [
        ("GET", "", None),
        ("GET", "/tree", None),
        ("GET", "/locate", None),
        ("GET", "/next", None),
        ("GET", "/decisions", None),
        (
            "POST",
            "/decisions/preview",
            {**target, "change_ids": [change_id], "decision": "accepted"},
        ),
        ("POST", "/decisions/bulk", {**target, "filters": {}, "decision": "accepted"}),
        (
            "PUT",
            "/decisions",
            {**target, "decisions": [{"change_id": change_id, "decision": "accepted"}]},
        ),
        ("POST", "/revise", {**target, "change_id": change_id}),
        ("POST", "/apply", target),
    ]
    with (
        patch("ontokit.services.project_service.ProjectService._get_project", return_value=private),
        patch("ontokit.api.routes.compare._resolve") as resolve,
    ):
        for method, suffix, body in routes:
            query = {**params, "entity": "urn:test:Entity"} if suffix == "/locate" else params
            response = client.request(method, path + suffix, params=query, json=body)
            assert response.status_code == 403, (suffix, response.text)
        resolve.assert_not_called()
    db.scalars.assert_not_awaited()


@pytest.fixture
def orphan_review(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    request: pytest.FixtureRequest,
) -> tuple[TestClient, dict]:
    request.getfixturevalue("project")
    request.getfixturevalue("store")
    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=DRAFT
        + b"""
            :Parent a owl:Class ; rdfs:subClassOf :Contract .
            :Child a owl:Class ; rdfs:subClassOf :Parent ; rdfs:label "Child" .
            :Grandchild a owl:Class ; rdfs:subClassOf :Child .
            :Shared a owl:Class ; rdfs:subClassOf :Parent, :Party .
            :related a owl:ObjectProperty .
            :Party :related :Parent ; rdfs:seeAlso :Parent .
        """,
        filename="ontology.ttl",
        message="Add hierarchy for orphan review",
        branch_name="draft",
    )
    client, _ = authed_client
    return client, _listing(client)


def _change(listing: dict, entity: str, kind: str = "entity_added") -> dict:
    return next(
        item
        for item in listing["items"]
        if item["entity"]["iri"].endswith(f"#{entity}") and item["change_type"] == kind
    )


@pytest.mark.parametrize("bulk", [False, True])
def test_orphan_preview_matches_conflict_without_writing(
    orphan_review: tuple[TestClient, dict], store: Session, bulk: bool
) -> None:
    client, listing = orphan_review
    parent = _change(listing, "Parent")
    child = _change(listing, "Child")
    body = {**_target(listing), "decision": "rejected"}
    filters = {"entity": [parent["entity"]["iri"]], "change_type": ["entity_added"]}
    preview = client.post(
        f"{DECISIONS}/preview",
        json={**body, **({"filters": filters} if bulk else {"change_ids": [parent["change_id"]]})},
    )
    assert preview.status_code == 200, preview.text
    orphans = preview.json()["orphans"]
    assert orphans == [
        {
            "iri": child["entity"]["iri"],
            "label": "Child",
            "change_ids": [
                item["change_id"] for item in listing["items"] if item["entity"] == child["entity"]
            ],
            "added_in_draft": True,
            "descendant_count": 1,
            "surviving_parents": [],
            "suggested_parents": [
                {
                    "iri": "http://example.org/onto#Contract",
                    "label": "Contract",
                    "reason": "parent of the rejected class",
                }
            ],
        }
    ]
    assert {item["change_id"] for item in preview.json()["closure"]} >= {
        item["change_id"]
        for item in listing["items"]
        if item["after"] and item["after"]["value"] == parent["entity"]["iri"]
    }
    if bulk:
        response = client.post(f"{DECISIONS}/bulk", json={**body, "filters": filters})
    else:
        response = client.put(
            DECISIONS,
            json={
                **_target(listing),
                "decisions": [{"change_id": parent["change_id"], "decision": "rejected"}],
            },
        )
    assert response.status_code == 409, response.text
    cascade = preview.json()["cascade"]
    assert cascade["will_overwrite"] == {"accepted": 0, "rejected": 0}
    assert cascade["changes"] > 0
    assert response.json() == {
        "detail": {"code": "orphans_need_decision", "orphans": orphans, "cascade": cascade}
    }
    assert list(store.scalars(select(CompareDecision))) == []


def test_reject_descendants_leaves_shared_class_and_preview_only_references(
    orphan_review: tuple[TestClient, dict],
) -> None:
    client, listing = orphan_review
    response = client.put(
        DECISIONS,
        json={
            **_target(listing),
            "decisions": [
                {"change_id": _change(listing, "Parent")["change_id"], "decision": "rejected"}
            ],
            "orphan_policy": "reject_descendants",
        },
    )
    assert response.status_code == 200, response.text
    reviewed = _listing(client)
    for name in ("Child", "Grandchild"):
        assert all(
            item["decision"]["decision"] == "rejected"
            for item in reviewed["items"]
            if item["entity"]["iri"].endswith(f"#{name}")
        )
    assert _change(reviewed, "Shared")["decision"] is None
    for item in reviewed["items"]:
        if item["entity"]["iri"].endswith("#Party"):
            assert item["decision"] is None


def test_leaving_orphan_flags_tree_and_apply_and_guards_acceptance(
    orphan_review: tuple[TestClient, dict],
    pull_requests: AsyncMock,
) -> None:
    client, listing = orphan_review
    response = client.put(
        DECISIONS,
        json={
            **_target(listing),
            "decisions": [
                {"change_id": _change(listing, "Parent")["change_id"], "decision": "rejected"}
            ],
            "orphan_policy": "leave_undecided",
        },
    )
    assert response.status_code == 200, response.text
    child = _change(_listing(client), "Child")
    assert child["needs_parent"] and child["decision"] is None
    root = client.get(f"{COMPARE}/tree", params={"base": "main", "head": "draft"}).json()
    assert (
        next(node for node in root["nodes"] if node["label"] == "Contract")["counts"][
            "needs_parent"
        ]
        == 1
    )
    response = client.put(
        DECISIONS,
        json={
            **_target(listing),
            "decisions": [{"change_id": child["change_id"], "decision": "accepted"}],
            "orphan_policy": "leave_undecided",
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "orphans_need_decision"
    _decide(
        client,
        listing,
        [
            {"change_id": _item(listing, "es")["change_id"], "decision": "accepted"},
        ],
    )
    applied = client.post(APPLY, json=_target(listing))
    assert applied.status_code == 201, applied.text
    assert applied.json()["left_out"]["needs_parent"] == 1
    pull_requests.assert_awaited_once()


@pytest.mark.parametrize("policy_on_accept", [False, True])
def test_reparent_records_rejected_link_and_accepted_reviewer_replacement(
    orphan_review: tuple[TestClient, dict], policy_on_accept: bool
) -> None:
    client, listing = orphan_review
    parent = _change(listing, "Parent")
    old_link = _change(listing, "Child", "parent_added")
    parent_rejection = [{"change_id": parent["change_id"], "decision": "rejected"}]
    if policy_on_accept:
        leave = client.put(
            DECISIONS,
            json={
                **_target(listing),
                "decisions": parent_rejection,
                "orphan_policy": "leave_undecided",
            },
        )
        assert leave.status_code == 200, leave.text
        entries = [{"change_id": _change(listing, "Child")["change_id"], "decision": "accepted"}]
    else:
        entries = parent_rejection
    response = client.put(
        DECISIONS,
        json={
            **_target(listing),
            "decisions": entries,
            "orphan_policy": "reparent",
        },
    )
    assert response.status_code == 200, response.text
    reviewed = _listing(client)
    assert reviewed["head_sha"] == response.json()["head_sha"] != listing["head_sha"]
    child_links = [
        item
        for item in reviewed["items"]
        if item["entity"]["iri"].endswith("#Child") and item["change_type"] == "parent_added"
    ]
    marks = {item["after"]["value"]: item for item in child_links}
    assert marks["http://example.org/onto#Parent"]["change_id"] == old_link["change_id"]
    assert marks["http://example.org/onto#Parent"]["decision"]["decision"] == "rejected"
    assert marks["http://example.org/onto#Parent"]["decision"]["state"] == "current"
    replacement = marks["http://example.org/onto#Contract"]
    assert replacement["origin"] == "human"
    assert replacement["decision"]["decision"] == "accepted"
    assert replacement["decision"]["user_id"] == "test-user-id"
    assert _change(reviewed, "Child")["decision"]["decision"] == "accepted"


def test_bulk_reject_parent_and_child_only_prompts_for_surviving_grandchild(
    orphan_review: tuple[TestClient, dict],
) -> None:
    client, listing = orphan_review
    body = {
        **_target(listing),
        "decision": "rejected",
        "filters": {
            "entity": [_change(listing, name)["entity"]["iri"] for name in ("Parent", "Child")],
            "change_type": ["entity_added"],
        },
    }
    preview = client.post(f"{DECISIONS}/preview", json=body)
    assert preview.status_code == 200, preview.text
    assert [orphan["label"] for orphan in preview.json()["orphans"]] == ["Grandchild"]
    result = client.post(f"{DECISIONS}/bulk", json={**body, "orphan_policy": "reject_descendants"})
    assert result.status_code == 200, result.text
    assert _change(_listing(client), "Grandchild")["decision"]["decision"] == "rejected"


@pytest.mark.parametrize("target", ["Parent", "Grandchild", "Outside"])
def test_reparent_refuses_unavailable_or_cyclic_targets(
    orphan_review: tuple[TestClient, dict], store: Session, target: str
) -> None:
    client, listing = orphan_review
    response = client.put(
        DECISIONS,
        json={
            **_target(listing),
            "decisions": [
                {"change_id": _change(listing, "Parent")["change_id"], "decision": "rejected"}
            ],
            "orphan_policy": "reparent",
            "orphan_parent": f"http://example.org/onto#{target}",
        },
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "invalid_orphan_parent"
    assert _listing(client)["head_sha"] == listing["head_sha"]
    assert list(store.scalars(select(CompareDecision))) == []


def test_reparent_restores_draft_and_marks_when_database_commit_fails(
    orphan_review: tuple[TestClient, dict],
    authed_client: tuple[TestClient, AsyncMock],
    store: Session,
) -> None:
    client, listing = orphan_review
    _, db = authed_client
    db.commit.side_effect = RuntimeError("decision write failed")
    response = client.put(
        DECISIONS,
        json={
            **_target(listing),
            "decisions": [
                {"change_id": _change(listing, "Parent")["change_id"], "decision": "rejected"}
            ],
            "orphan_policy": "reparent",
        },
    )
    assert response.status_code == 503, response.text
    assert _listing(client)["head_sha"] == listing["head_sha"]
    assert list(store.scalars(select(CompareDecision))) == []


def test_apply_drops_legacy_accepted_orphan_and_its_dependent_subtree(
    orphan_review: tuple[TestClient, dict],
    store: Session,
    pull_requests: AsyncMock,
) -> None:
    client, listing = orphan_review
    # Accept the attached subtree, then simulate a historical partial decision
    # that bypassed the new policy (leaving the accepted class in the ledger).
    _decide(
        client,
        listing,
        [
            {
                "change_id": _change(listing, name, "parent_added")["change_id"],
                "decision": "accepted",
            }
            for name in ("Parent", "Child", "Grandchild")
        ]
        + [{"change_id": _item(listing, "es")["change_id"], "decision": "accepted"}],
    )
    old_link = store.scalars(
        select(CompareDecision).where(
            CompareDecision.change_id == _change(listing, "Child", "parent_added")["change_id"]
        )
    ).one()
    old_link.decision = "rejected"
    store.commit()
    applied = client.post(APPLY, json=_target(listing))
    assert applied.status_code == 201, applied.text
    assert applied.json()["applied"] == 3  # Parent, its placement, and the unrelated label.
    assert applied.json()["left_out"]["needs_parent"] == 2
    pull_requests.assert_awaited_once()


def test_reparent_refuses_class_with_removed_declaration_even_if_still_referenced(
    orphan_review: tuple[TestClient, dict], git: BareGitRepositoryService, store: Session
) -> None:
    client, listing = orphan_review
    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=ORIGINAL + b":Gone a owl:Class .",
        filename="ontology.ttl",
        message="Declare the old class",
        branch_name="main",
    )
    repo = git.get_repository(PROJECT_ID)
    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=repo.read_file(listing["head_sha"], "ontology.ttl")
        + b"\n:Party rdfs:subClassOf :Gone .",
        filename="ontology.ttl",
        message="Keep a reference to the removed class",
        branch_name="draft",
    )
    listing = _listing(client)
    response = client.put(
        DECISIONS,
        json={
            **_target(listing),
            "decisions": [
                {"change_id": _change(listing, "Parent")["change_id"], "decision": "rejected"}
            ],
            "orphan_policy": "reparent",
            "orphan_parent": "http://example.org/onto#Gone",
        },
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "invalid_orphan_parent"
    assert _listing(client)["head_sha"] == listing["head_sha"]
    assert list(store.scalars(select(CompareDecision))) == []


def test_bulk_accept_checks_left_out_parent_link_then_reparents(
    orphan_review: tuple[TestClient, dict],
    store: Session,
) -> None:
    client, listing = orphan_review
    child = _change(listing, "Child")
    body = {
        **_target(listing),
        "decision": "accepted",
        "filters": {"entity": [child["entity"]["iri"]], "change_type": ["entity_added"]},
    }
    preview = client.post(f"{DECISIONS}/preview", json=body)
    assert preview.status_code == 200, preview.text
    assert [orphan["iri"] for orphan in preview.json()["orphans"]] == [child["entity"]["iri"]]
    blocked = client.post(f"{DECISIONS}/bulk", json=body)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"]["orphans"] == preview.json()["orphans"]
    assert list(store.scalars(select(CompareDecision))) == []
    moved = client.post(
        f"{DECISIONS}/bulk",
        json={
            **body,
            "orphan_policy": "reparent",
            "orphan_parent": "http://example.org/onto#Party",
        },
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["head_sha"] != listing["head_sha"]
    assert _change(_listing(client), "Child")["decision"]["decision"] == "accepted"


def _accept_child(client: TestClient, listing: dict) -> str:
    child = _change(listing, "Child")["change_id"]
    response = client.put(
        DECISIONS,
        json={
            **_target(listing),
            "decisions": [
                {"change_id": item["change_id"], "decision": "accepted"}
                for item in listing["items"]
                if item["entity"]["iri"].endswith(("#Parent", "#Child"))
            ],
        },
    )
    assert response.status_code == 200, response.text
    return child


@pytest.mark.parametrize("bulk", [False, True])
def test_cascade_overturning_accepted_mark_needs_overwrite(
    orphan_review: tuple[TestClient, dict], store: Session, bulk: bool
) -> None:
    client, listing = orphan_review
    child = _accept_child(client, listing)
    parent = _change(listing, "Parent")
    if bulk:
        # Bulk selects only undecided changes, so reopen the parent's declaration first.
        reopened = client.put(
            DECISIONS,
            json={
                **_target(listing),
                "decisions": [{"change_id": parent["change_id"], "decision": "pending"}],
            },
        )
        assert reopened.status_code == 200, reopened.text
    target = _target(listing)
    filters = {"entity": [parent["entity"]["iri"]], "change_type": ["entity_added"]}
    ask = {**target, "decision": "rejected"}

    preview = client.post(
        f"{DECISIONS}/preview",
        json={**ask, "change_ids": [parent["change_id"]]},
    ).json()
    refused = preview["cascade"]
    assert refused["will_overwrite"]["accepted"] >= 1

    def write(**extra: object) -> object:
        if bulk:
            scope = {**filters, "decision": ["undecided", "accepted"]} if extra else filters
            return client.post(
                f"{DECISIONS}/bulk",
                json={**ask, "filters": scope, "orphan_policy": "reject_descendants", **extra},
            )
        return client.put(
            DECISIONS,
            json={
                **target,
                "decisions": [{"change_id": parent["change_id"], "decision": "rejected"}],
                "orphan_policy": "reject_descendants",
                **extra,
            },
        )

    marks_before = {r.change_id: r.decision for r in store.scalars(select(CompareDecision))}
    response = write()
    assert response.status_code == 409, response.text  # type: ignore[attr-defined]
    detail = response.json()["detail"]  # type: ignore[attr-defined]
    assert detail["code"] == "count_mismatch"
    assert detail["cascade"] == refused
    assert {r.change_id: r.decision for r in store.scalars(select(CompareDecision))} == marks_before
    assert marks_before[child] == "accepted"

    response = write(overwrite=True, **({"expected_count": 2} if bulk else {}))
    assert response.status_code == 200, response.text  # type: ignore[attr-defined]
    stored = {r.change_id: r.decision for r in store.scalars(select(CompareDecision))}
    assert stored[child] == "rejected"


def test_cascade_without_accepted_marks_needs_no_overwrite(
    orphan_review: tuple[TestClient, dict],
) -> None:
    client, listing = orphan_review
    parent = _change(listing, "Parent")
    response = client.put(
        DECISIONS,
        json={
            **_target(listing),
            "decisions": [{"change_id": parent["change_id"], "decision": "rejected"}],
            "orphan_policy": "reject_descendants",
        },
    )
    assert response.status_code == 200, response.text
