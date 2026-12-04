"""Exercise compare revision through the API with a fake LLM and real ledger writes."""

import asyncio
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.models.ai_proposed_statement import AIProposedStatement
from ontokit.models.llm_config import ProjectLLMConfig
from ontokit.services.compare_service import statement_hash
from tests.unit.test_compare_decision_state import _commit, _marks
from tests.unit.test_compare_decisions import (
    COMPARE,
    DRAFT,
    PROJECT_ID,
    _decide,
    _item,
    _listing,
    _target,
)
from tests.unit.test_compare_decisions import git as git
from tests.unit.test_compare_decisions import project as project
from tests.unit.test_compare_decisions import store as store

REVISE = f"{COMPARE}/revise"
RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
ALT_LABEL = "http://www.w3.org/2004/02/skos/core#altLabel"
SUBCLASS = "http://www.w3.org/2000/01/rdf-schema#subClassOf"
CONTRACT = "http://example.org/onto#Contract"
PARTY = "http://example.org/onto#Party"

pytestmark = pytest.mark.usefixtures("project", "git")


@pytest.fixture
def proposals(authed_client: tuple[TestClient, AsyncMock], store: Session) -> Session:
    AIProposedStatement.__table__.create(store.get_bind())  # type: ignore[attr-defined]
    _, db = authed_client
    db.execute.side_effect = store.execute
    db.add_all = store.add_all
    db.flush.side_effect = store.flush
    return store


def _seed(
    db: Session,
    value: str,
    *,
    predicate: str = RDFS_LABEL,
    language: str | None = "es",
    kind: str = "literal",
) -> None:
    db.add(
        AIProposedStatement(
            project_id=PROJECT_ID,
            batch_id=uuid4(),
            branch="draft",
            action="add",
            subject=CONTRACT,
            predicate=predicate,
            object_kind=kind,
            object_value=value,
            language=language,
            statement_hash=statement_hash(CONTRACT, predicate, kind, value, language, None),
            source="draft_intake",
            user_id="reviewer",
        )
    )
    db.commit()


@pytest.fixture
def model() -> Iterator[MagicMock]:
    with (
        patch("ontokit.services.compare_revise_service._get_llm_config") as config,
        patch("ontokit.services.compare_revise_service._get_redis") as redis,
        patch("ontokit.services.compare_revise_service.check_rate_limit") as rate,
        patch("ontokit.services.compare_revise_service.check_budget") as budget,
        patch("ontokit.services.compare_revise_service.get_provider") as provider,
        patch("ontokit.core.database.async_session_maker") as audit_session,
        patch("ontokit.services.llm.metering.reserve_llm_call") as reserve,
        patch("ontokit.services.llm.metering.finalize_llm_call"),
    ):
        config.return_value = ProjectLLMConfig(
            provider="ollama",
            model="test-model",
            monthly_budget_usd=1,
            daily_cap_usd=1,
        )
        redis.return_value = MagicMock()
        rate.return_value = True
        budget.return_value = (True, "")
        provider.return_value.chat = AsyncMock(
            return_value=('{"value":"Acuerdo jurídico"}', 80, 12)
        )
        audit_session.return_value = MagicMock()
        reserve.return_value = (uuid4(), None)
        calls = MagicMock()
        for name, mock in (
            ("config", config),
            ("rate", rate),
            ("budget", budget),
            ("provider", provider),
            ("reserve", reserve),
            ("chat", provider.return_value.chat),
        ):
            calls.attach_mock(mock, name)
        yield calls


def _post(client: TestClient, listing: dict, item: dict):
    return client.post(REVISE, json={**_target(listing), "change_id": item["change_id"]})


def test_revise_commits_one_ai_spanish_label_and_links_the_previous_decision(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    proposals: Session,
    model: MagicMock,
) -> None:
    _seed(proposals, "Contrato")
    client, _ = authed_client
    listing = _listing(client)
    old = _item(listing, "es")
    _decide(
        client,
        listing,
        [
            {"change_id": old["change_id"], "decision": "accepted", "edited_value": "Convenio"},
        ],
    )

    response = _post(client, listing, old)
    assert response.status_code == 200, response.text
    payload = response.json()
    item = payload["change"]
    assert payload["head_sha"] != listing["head_sha"]
    assert payload["supersedes"] == {"change_id": old["change_id"], "decision": "accepted"}
    assert item["origin"] == "ai" and item["decision"] is None
    assert item["after"] == {
        "kind": "literal",
        "value": "Acuerdo jurídico",
        "language": "es",
        "datatype": None,
    }
    assert item["supersedes"]["edited_value"]["value"] == "Convenio"
    repo = git.get_repository(PROJECT_ID)
    content = repo.read_file(payload["head_sha"], "ontology.ttl")
    assert "Acuerdo jurídico".encode() in content and b'"Contrato"' not in content
    assert repo.get_branch_commit_hash("main") == listing["base_sha"]
    current = _item(_listing(client), "es")
    assert current == item
    mark = _marks(client)[old["change_id"]]
    assert (mark["state"], mark["superseded_by"]) == ("superseded", item["change_id"])
    (proposal,) = proposals.scalars(
        select(AIProposedStatement).where(AIProposedStatement.source == "compare_revise")
    )
    assert proposal.object_value == "Acuerdo jurídico"
    assert proposal.action == "add" and proposal.model == "test-model"
    assert [call[0] for call in model.mock_calls[:6]] == [
        "config",
        "rate",
        "budget",
        "provider",
        "reserve",
        "chat",
    ]


def test_revise_only_supersedes_the_selected_synonym(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    proposals: Session,
    model: MagicMock,
) -> None:
    values = ["Pacto", "Acuerdo", "Convenio"]
    draft = DRAFT + b"".join(
        f':Contract <{ALT_LABEL}> "{value}"@es .\n'.encode() for value in values
    )
    _commit(git, draft)
    for value in values:
        _seed(proposals, value, predicate=ALT_LABEL)
    client, _ = authed_client
    listing = _listing(client)
    synonyms = {i["after"]["value"]: i for i in listing["items"] if i["property"] == ALT_LABEL}
    _decide(
        client,
        listing,
        [{"change_id": i["change_id"], "decision": "accepted"} for i in synonyms.values()],
    )

    response = _post(client, listing, synonyms["Pacto"])
    assert response.status_code == 200, response.text
    new_id = response.json()["change"]["change_id"]
    marks = _marks(client)
    assert marks[synonyms["Pacto"]["change_id"]]["superseded_by"] == new_id
    for value in ("Acuerdo", "Convenio"):
        assert marks[synonyms[value]["change_id"]]["state"] == "current"
        assert marks[synonyms[value]["change_id"]]["superseded_by"] is None
    assert [i["change_id"] for i in _listing(client)["items"] if i["supersedes"]] == [new_id]
    model.chat.assert_awaited_once()


@pytest.mark.parametrize("structural", [False, True])
def test_revise_refuses_human_and_structural_changes(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    proposals: Session,
    model: MagicMock,
    structural: bool,
) -> None:
    if structural:
        _commit(git, DRAFT + b":Contract rdfs:subClassOf :Party .")
        _seed(proposals, PARTY, predicate=SUBCLASS, language=None, kind="iri")
    client, _ = authed_client
    listing = _listing(client)
    item = (
        next(i for i in listing["items"] if i["property"] == SUBCLASS)
        if structural
        else _item(listing, "es")
    )
    response = _post(client, listing, item)
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "not_revisable"
    model.chat.assert_not_awaited()


@pytest.mark.parametrize("move_during_call", [False, True])
def test_revise_refuses_a_moved_head(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    proposals: Session,
    model: MagicMock,
    move_during_call: bool,
) -> None:
    _seed(proposals, "Contrato")
    client, _ = authed_client
    listing = _listing(client)

    async def move(*_args, **_kwargs):
        _commit(git, DRAFT + b':Party rdfs:comment "Concurrent edit" .')
        return '{"value":"Acuerdo jurídico"}', 80, 12

    if move_during_call:
        model.chat.side_effect = move
    else:
        asyncio.run(move())
    response = _post(client, listing, _item(listing, "es"))
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["head_sha"] == git.get_repository(
        PROJECT_ID
    ).get_branch_commit_hash("draft")
    assert len(list(proposals.scalars(select(AIProposedStatement)))) == 1
    assert model.chat.await_count == int(move_during_call)


@pytest.mark.parametrize("text", ["", '{"value":"Contrato"}'])
def test_model_failure_keeps_head_and_decision(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    proposals: Session,
    model: MagicMock,
    text: str,
) -> None:
    _seed(proposals, "Contrato")
    client, _ = authed_client
    listing = _listing(client)
    old = _item(listing, "es")
    _decide(client, listing, [{"change_id": old["change_id"], "decision": "accepted"}])
    model.chat.return_value = (text, 80, 1)
    response = _post(client, listing, old)
    assert response.status_code == 502, response.text
    assert response.json()["detail"]["code"] == "model_failed"
    assert git.get_repository(PROJECT_ID).get_branch_commit_hash("draft") == listing["head_sha"]
    assert len(list(proposals.scalars(select(AIProposedStatement)))) == 1
    assert _marks(client)[old["change_id"]]["state"] == "current"


@pytest.mark.parametrize(
    ("gate", "status"),
    [
        ("role", 403),
        ("config", 400),
        ("rate", 429),
        ("budget", 402),
        ("reserve", 402),
    ],
)
def test_revise_reuses_generation_gates(
    authed_client: tuple[TestClient, AsyncMock],
    proposals: Session,
    model: MagicMock,
    project: MagicMock,
    gate: str,
    status: int,
) -> None:
    _seed(proposals, "Contrato")
    client, _ = authed_client
    listing = _listing(client)
    if gate == "role":
        project.user_role = "viewer"
    elif gate == "config":
        model.config.return_value = None
    elif gate == "rate":
        model.rate.return_value = False
    elif gate == "budget":
        model.budget.return_value = (False, "daily_cap_reached")
    else:
        model.reserve.return_value = (None, "monthly_budget_exhausted")
    response = _post(client, listing, _item(listing, "es"))
    assert response.status_code == status, response.text
    model.chat.assert_not_awaited()


def test_revise_returns_missing_change_or_non_branch_errors_without_calling_model(
    authed_client: tuple[TestClient, AsyncMock], proposals: Session, model: MagicMock
) -> None:
    _seed(proposals, "Contrato")
    client, _ = authed_client
    listing = _listing(client)
    missing = _post(client, listing, {"change_id": "0" * 32})
    assert missing.status_code == 404
    immutable = client.post(
        REVISE,
        json={
            **_target(listing),
            "head": listing["head_sha"],
            "change_id": _item(listing, "es")["change_id"],
        },
    )
    assert immutable.status_code == 422
    model.chat.assert_not_awaited()


def test_revise_rolls_back_git_and_both_ledgers_on_failed_db_commit(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    proposals: Session,
    model: MagicMock,
) -> None:
    _seed(proposals, "Contrato")
    client, db = authed_client
    listing = _listing(client)
    old = _item(listing, "es")
    _decide(client, listing, [{"change_id": old["change_id"], "decision": "accepted"}])
    with patch.object(db, "commit", AsyncMock(side_effect=RuntimeError("Write failed"))):
        response = _post(client, listing, old)

    assert response.status_code == 503, response.text
    assert git.get_repository(PROJECT_ID).get_branch_commit_hash("draft") == listing["head_sha"]
    assert len(list(proposals.scalars(select(AIProposedStatement)))) == 1
    assert _marks(client)[old["change_id"]]["state"] == "current"
    model.chat.assert_awaited_once()


def test_revise_preserves_ai_edited_changed_literal_and_pending_mark_history(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    proposals: Session,
    model: MagicMock,
) -> None:
    from tests.unit.test_compare_decisions import ORIGINAL

    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=ORIGINAL + b':Contract rdfs:label "Pacto"@es .',
        filename="ontology.ttl",
        message="Existing Spanish label",
        branch_name="main",
    )
    _seed(proposals, "Convenio")
    client, _ = authed_client
    listing = _listing(client)
    old = _item(listing, "es")
    assert (old["origin"], old["change_type"]) == ("ai_edited", "label_changed")
    _decide(client, listing, [{"change_id": old["change_id"], "decision": "pending"}])

    response = _post(client, listing, old)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["supersedes"] == {"change_id": old["change_id"], "decision": "pending"}
    assert payload["change"]["supersedes"] is None
    assert payload["change"]["change_type"] == "label_changed"
    assert payload["change"]["before"] == old["before"]
    assert _marks(client)[old["change_id"]]["superseded_by"] == payload["change"]["change_id"]
    model.chat.assert_awaited_once()


def test_revise_will_not_commit_to_the_default_branch(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    proposals: Session,
    model: MagicMock,
) -> None:
    _seed(proposals, "Contrato")
    proposal = proposals.scalars(select(AIProposedStatement)).one()
    proposal.branch = "main"
    proposals.commit()
    git.create_branch(PROJECT_ID, "baseline", "main")
    commit = git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=DRAFT,
        filename="ontology.ttl",
        message="Proposals on the default branch",
        branch_name="main",
    )
    client, _ = authed_client
    listing = _listing(client, base="baseline", head="main")
    response = client.post(
        REVISE,
        json={
            **_target(listing),
            "base": "baseline",
            "head": "main",
            "change_id": _item(listing, "es")["change_id"],
        },
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "not_revisable"
    model.chat.assert_not_awaited()
    assert git.get_repository(PROJECT_ID).get_branch_commit_hash("main") == commit.hash


def test_revise_preserves_the_link_on_a_resurfaced_superseded_proposal(
    authed_client: tuple[TestClient, AsyncMock],
    proposals: Session,
    model: MagicMock,
) -> None:
    from tests.unit.test_compare_decision_state import _supersede

    _seed(proposals, "Contrato")
    client, db = authed_client
    listing = _listing(client)
    old = _item(listing, "es")
    _decide(client, listing, [{"change_id": old["change_id"], "decision": "accepted"}])
    replacement = "a" * 32
    _supersede(db, old["change_id"], replacement)
    response = _post(client, listing, old)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == {
        "code": "change_superseded",
        "change_id": old["change_id"],
        "superseded_by": replacement,
    }
    assert _marks(client)[old["change_id"]]["superseded_by"] == replacement
    model.chat.assert_not_awaited()
