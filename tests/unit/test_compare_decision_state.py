"""Review marks follow proposal content across compare snapshots."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.models import CompareDecision
from ontokit.services.compare_decision_service import CompareDecisionService
from tests.unit.test_compare_decisions import (
    APPLY,
    COMPARE,
    DECISIONS,
    DRAFT,
    ORIGINAL,
    PROJECT_ID,
    _change,
    _decide,
    _item,
    _listing,
    _target,
)
from tests.unit.test_compare_decisions import git as git
from tests.unit.test_compare_decisions import project as project
from tests.unit.test_compare_decisions import pull_requests as pull_requests
from tests.unit.test_compare_decisions import store as store

pytestmark = pytest.mark.usefixtures("project", "store")


def _commit(git: BareGitRepositoryService, content: bytes) -> None:
    git.commit_changes(
        project_id=PROJECT_ID,
        ontology_content=content,
        filename="ontology.ttl",
        message="Update proposals",
        branch_name="draft",
    )


def _marks(client: TestClient) -> dict[str, dict]:
    response = client.get(DECISIONS, params={"base": "main", "head": "draft", "limit": 500})
    assert response.status_code == 200, response.text
    return {mark["change_id"]: mark for mark in response.json()["items"]}


def test_apply_keeps_499_accepted_changes_when_one_proposal_is_superseded(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    pull_requests: AsyncMock,
) -> None:
    client, db = authed_client
    draft = ORIGINAL + b':Contract <http://www.w3.org/2004/02/skos/core#definition> "Old"@en .\n'
    draft += b"".join(f':Contract rdfs:label "Synonym {i}"@en .\n'.encode() for i in range(499))
    _commit(git, draft)
    first = _listing(client, limit=500)
    assert len(first["items"]) == 500
    _decide(
        client,
        first,
        [{"change_id": item["change_id"], "decision": "accepted"} for item in first["items"]],
    )
    old = next(i for i in first["items"] if i["change_type"] == "definition_added")

    _commit(git, draft.replace(b'"Old"@en', b'"New"@en'))
    next_listing = _listing(client, limit=500)
    new = next(i for i in next_listing["items"] if i["change_type"] == "definition_added")
    _supersede(db, old["change_id"], new["change_id"])
    listing = _listing(client, limit=500)
    assert (
        sum(
            i["decision"] is not None and i["decision"]["state"] == "current"
            for i in listing["items"]
        )
        == 499
    )
    assert _marks(client)[old["change_id"]]["state"] == "superseded"
    replacement = next(i for i in listing["items"] if i["change_id"] == new["change_id"])
    assert replacement["decision"] is None
    assert replacement["supersedes"] == {
        "change_id": old["change_id"],
        "decision": "accepted",
        "edited_value": None,
    }
    response = client.post(APPLY, json=_target(listing))
    assert response.status_code == 201, response.text
    assert response.json()["applied"] == 499
    assert response.json()["left_out"] == {
        "undecided": 1,
        "stale": 0,
        "superseded": 1,
        "dependency_left_out": 0,
        "needs_parent": 0,
    }
    pull_requests.assert_awaited_once()


def _supersede(db: AsyncMock, old_id: str, new_id: str) -> None:
    async def write() -> None:
        await CompareDecisionService(db).supersede(PROJECT_ID, "main", "draft", old_id, new_id)
        await db.commit()

    asyncio.run(write())


def test_dependency_edit_stales_marks_and_needs_renewal_selects_live_rows(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    pull_requests: AsyncMock,
) -> None:
    client, db = authed_client
    draft = (
        DRAFT
        + b':Lease a owl:Class ; rdfs:subClassOf :Party ; rdfs:label "Lease"@en . :Contract rdfs:seeAlso :Lease .'
    )
    _commit(git, draft)
    first = _listing(client)
    old_label = next(i for i in first["items"] if i["after"]["value"] == "Lease")
    edge = next(
        i
        for i in first["items"]
        if i["after"]["value"].endswith("#Lease") and i["change_type"] == "edge_added"
    )
    french = _item(first, "fr")
    spanish = _item(first, "es")
    _decide(
        client,
        first,
        [
            {"change_id": i["change_id"], "decision": "accepted"}
            for i in (old_label, edge, french, spanish, _change(first, "Lease", "parent_added"))
        ],
    )

    edited = draft.replace(b'"Lease"@en', b'"New Lease"@en').replace(
        b'"Contrato"@es', b'"Nuevo"@es'
    )
    _commit(git, edited)
    new = _item(_listing(client), "es")
    _supersede(db, spanish["change_id"], new["change_id"])
    marks = _marks(client)
    assert marks[old_label["change_id"]]["state"] == "stale"
    assert marks[edge["change_id"]]["state"] == "stale"
    assert marks[french["change_id"]]["state"] == "current"
    renewal = _listing(client, decision="needs_renewal")
    assert {i["change_id"] for i in renewal["items"]} == {
        edge["change_id"],
        new["change_id"],
        _change(first, "Lease", "parent_added")["change_id"],
    }
    filters = {"base": "main", "head": "draft", "decision": "needs_renewal"}
    tree = client.get(f"{COMPARE}/tree", params=filters)
    assert tree.status_code == 200, tree.text
    counts = [row["counts"] for row in tree.json()["nodes"]]
    assert sum(row["matching"] for row in counts) == 3
    assert sum(row["undecided"] for row in counts) == 1
    next_edge = client.get(f"{COMPARE}/next", params={**filters, "change_type": "edge_added"})
    assert next_edge.json()["change"]["decision"]["state"] == "stale"
    preview = {
        **_target(renewal),
        "decision": "accepted",
        "filters": {"change_type": ["edge_added"], "decision": ["needs_renewal"]},
    }
    assert client.post(f"{DECISIONS}/preview", json=preview).json()["will_change"] == 0
    preview["filters"]["decision"].append("accepted")
    scoped = client.post(f"{DECISIONS}/preview", json={**preview, "overwrite": True}).json()
    assert (scoped["will_change"], scoped["will_overwrite"]) == (1, 1)
    response = client.post(APPLY, json=_target(renewal))
    assert response.status_code == 201, response.text
    assert response.json()["applied"] == 1  # French label. The former parent mark is stale.
    assert response.json()["left_out"]["stale"] == 3
    pull_requests.assert_awaited_once()


def test_legacy_null_fingerprint_keeps_independent_mark_current(
    authed_client: tuple[TestClient, AsyncMock], git: BareGitRepositoryService, store: Session
) -> None:
    client, _ = authed_client
    first = _listing(client)
    change_id = _item(first, "es")["change_id"]
    _decide(client, first, [{"change_id": change_id, "decision": "accepted"}])
    mark = store.scalars(select(CompareDecision)).one()
    mark.dependency_fingerprint = None
    store.commit()
    _commit(git, DRAFT + b':Party rdfs:comment "Unrelated" .')
    assert _marks(client)[change_id]["state"] == "current"


def test_apply_leaves_out_a_current_acceptance_with_an_unaccepted_dependency(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    pull_requests: AsyncMock,
) -> None:
    client, _ = authed_client
    _commit(git, DRAFT + b':Lease a owl:Class ; rdfs:subClassOf :Party ; rdfs:label "Lease"@en .')
    listing = _listing(client)
    label = next(i for i in listing["items"] if i["after"]["value"] == "Lease")
    _decide(
        client,
        listing,
        [
            {"change_id": i["change_id"], "decision": "accepted"}
            for i in (label, _item(listing, "fr"), _change(listing, "Lease", "parent_added"))
        ],
    )
    # Closure accepted the declaration with its dependent. Reset it to exercise apply's guard.
    _decide(client, listing, [{"change_id": label["depends_on"], "decision": "pending"}])
    response = client.post(APPLY, json=_target(listing))
    assert response.status_code == 201, response.text
    assert response.json()["applied"] == 1
    assert response.json()["left_out"]["dependency_left_out"] == 2
    pull_requests.assert_awaited_once()


def test_next_preserves_dependency_state_and_replacement_metadata_on_warm_reads(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    client, db = authed_client
    _commit(git, DRAFT + b':Lease a owl:Class ; rdfs:subClassOf :Party ; rdfs:label "Lease"@en .')
    listing = _listing(client)
    label = next(item for item in listing["items"] if item["after"]["value"] == "Lease")
    old = _item(listing, "es")
    _decide(
        client,
        listing,
        [
            {"change_id": label["change_id"], "decision": "accepted"},
            {
                "change_id": _change(listing, "Lease", "parent_added")["change_id"],
                "decision": "accepted",
            },
            {"change_id": old["change_id"], "decision": "accepted", "edited_value": "Convenio"},
        ],
    )
    _commit(
        git,
        DRAFT.replace(b'"Contrato"', b'"Nuevo"')
        + b':Lease a owl:Class ; rdfs:subClassOf :Party ; rdfs:label "Lease"@en .',
    )
    listing = _listing(client)
    new = _item(listing, "es")
    _supersede(db, old["change_id"], new["change_id"])
    _decide(client, listing, [{"change_id": new["change_id"], "decision": "accepted"}])

    async def revision(*_args: object) -> int:
        return 42

    monkeypatch.setattr(CompareDecisionService, "ledger_revision", revision)
    db.get_bind = MagicMock(
        return_value=SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    )
    params = {"base": "main", "head": "draft", "decision": "accepted"}
    for item in (label, new):
        response = client.get(
            f"{COMPARE}/next",
            params={**params, "entity": item["entity"]["iri"], "language": item["language"]},
        )
        assert response.status_code == 200, response.text
        change = response.json()["change"]
        assert change["change_id"] == item["change_id"]
        assert change["decision"]["state"] == "current"
        if item is new:
            assert change["supersedes"]["change_id"] == old["change_id"]


@pytest.mark.usefixtures("git")
def test_resurfaced_superseded_mark_stays_out_of_next_and_cannot_be_overwritten(
    authed_client: tuple[TestClient, AsyncMock],
) -> None:
    client, db = authed_client
    listing = _listing(client)
    item = _item(listing, "es")
    _decide(client, listing, [{"change_id": item["change_id"], "decision": "accepted"}])
    _supersede(db, item["change_id"], "a" * 32)
    params = {"base": "main", "head": "draft", "entity": item["entity"]["iri"], "language": "es"}
    assert client.get(f"{COMPARE}/next", params={**params, "decision": "accepted"}).json() == {
        "change": None,
        "path": [],
    }
    put = client.put(
        DECISIONS,
        json={
            **_target(listing),
            "decisions": [{"change_id": item["change_id"], "decision": "accepted"}],
        },
    )
    assert put.status_code == 409, put.text
    assert put.json()["detail"]["code"] == "change_superseded"
    assert _marks(client)[item["change_id"]]["state"] == "superseded"
