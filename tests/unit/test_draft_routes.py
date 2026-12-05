"""Route tests for POST /api/v1/projects/{id}/drafts against a real bare repository."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from rdflib import Graph

from ontokit.api.routes.drafts import get_git
from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.main import app
from ontokit.models.branch_metadata import BranchMetadata
from ontokit.services.compare_service import compare_cache

PROJECT_ID = UUID("12345678-1234-5678-1234-567812345678")
URL = f"/api/v1/projects/{PROJECT_ID}/drafts"

ORIGINAL = b"""@prefix : <http://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
:Contract a owl:Class ; rdfs:label "Contract"@en .
"""

ENRICHED_XML = b"""<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#"
         xmlns:owl="http://www.w3.org/2002/07/owl#">
  <owl:Class rdf:about="http://example.org/onto#Contract">
    <rdfs:label xml:lang="en">Contract</rdfs:label>
    <rdfs:label xml:lang="es">Contrato</rdfs:label>
  </owl:Class>
  <owl:Class rdf:about="http://example.org/onto#Lease">
    <rdfs:label xml:lang="en">Lease</rdfs:label>
    <rdfs:subClassOf rdf:resource="http://example.org/onto#Contract"/>
  </owl:Class>
</rdf:RDF>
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
        project_name="Drafts",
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
    with patch("ontokit.api.routes.drafts.get_project_service", return_value=service):
        yield project


@pytest.fixture
def rate() -> Iterator[AsyncMock]:
    check = AsyncMock(return_value=True)
    with (
        patch("ontokit.api.routes.drafts._get_redis", return_value=object()),
        patch("ontokit.api.routes.drafts.check_rate_limit", check),
    ):
        yield check


@pytest.fixture
def record() -> Iterator[AsyncMock]:
    recorder = AsyncMock(return_value=7)
    with (
        patch("ontokit.api.routes.drafts.StatementOriginService") as cls,
        patch("ontokit.api.routes.drafts.enqueue_change_history", AsyncMock()),
    ):
        cls.return_value.record = recorder
        yield recorder


def _post(client: TestClient, content: bytes, filename: str, **form: str):  # type: ignore[no-untyped-def]
    return client.post(URL, files={"file": (filename, content)}, data=form)


@pytest.mark.usefixtures("project")
class TestDraftIntake:
    def test_commits_normalized_draft_and_records_the_batch(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,
        rate: AsyncMock,
        record: AsyncMock,
    ) -> None:
        client, session = authed_client
        session.add = Mock()
        response = _post(client, ENRICHED_XML, "enriched.owl", name="Spanish labels!", model="m-1")
        assert response.status_code == 201, response.text
        data = response.json()

        assert data["branch"].startswith("draft/spanish-labels-")
        assert data["branch"].endswith(data["batch_id"].replace("-", "")[:8])
        assert data["base"] == "main"
        repo = git.get_repository(PROJECT_ID)
        assert data["head_sha"] == repo.get_branch_commit_hash(data["branch"])
        assert data["base_sha"] == repo.get_branch_commit_hash("main")
        assert data["changes"] == 4
        assert data["statements_recorded"] == 7
        assert "head=draft%2Fspanish-labels-" in data["compare_url"]

        committed = repo.read_file(data["head_sha"], "ontology.ttl").decode()
        assert committed.lstrip().startswith("@prefix")
        graph = Graph().parse(data=committed, format="turtle")
        assert len(graph) == 6

        kwargs = record.await_args.kwargs
        assert kwargs["branch"] == data["branch"]
        assert str(kwargs["batch_id"]) == data["batch_id"]
        assert kwargs["source"] == "draft_intake"
        assert kwargs["model"] == "m-1"
        assert len(kwargs["items"]) == 4
        assert rate.await_args.args[1:] == (str(PROJECT_ID), "test-user-id", "editor")
        session.commit.assert_awaited()
        owner = session.add.call_args.args[0]
        assert isinstance(owner, BranchMetadata)
        assert (owner.project_id, owner.branch_name, owner.created_by_id) == (
            PROJECT_ID,
            data["branch"],
            "test-user-id",
        )
        assert compare_cache.get(
            (str(PROJECT_ID), "ontology.ttl", data["base_sha"], data["head_sha"])
        )

    def test_draft_without_changes_is_refused_and_leaves_no_branch(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,
        rate: AsyncMock,  # noqa: ARG002
        record: AsyncMock,
    ) -> None:
        client, _ = authed_client
        response = _post(client, ORIGINAL, "same.ttl")
        assert response.status_code == 422
        assert [b.name for b in git.list_branches(PROJECT_ID)] == ["main"]
        record.assert_not_awaited()

    def test_database_failure_removes_the_branch(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,
        rate: AsyncMock,  # noqa: ARG002
        record: AsyncMock,
    ) -> None:
        record.side_effect = RuntimeError("database down")
        client, session = authed_client
        response = _post(client, ENRICHED_XML, "enriched.owl")
        assert response.status_code == 503
        assert [b.name for b in git.list_branches(PROJECT_ID)] == ["main"]
        session.rollback.assert_awaited()

    @pytest.mark.parametrize(
        ("content", "filename", "code"),
        [
            (b"not turtle at all {", "bad.ttl", 422),
            (b"", "empty.ttl", 422),
            (b"x", "draft.pdf", 422),
        ],
    )
    def test_rejects_unreadable_files(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,  # noqa: ARG002
        rate: AsyncMock,  # noqa: ARG002
        record: AsyncMock,  # noqa: ARG002
        content: bytes,
        filename: str,
        code: int,
    ) -> None:
        client, _ = authed_client
        assert _post(client, content, filename).status_code == code

    def test_size_gate(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,  # noqa: ARG002
        rate: AsyncMock,
        record: AsyncMock,  # noqa: ARG002
    ) -> None:
        client, _ = authed_client
        with patch("ontokit.api.routes.drafts.MAX_DRAFT_FILE_SIZE", 10):
            assert _post(client, ENRICHED_XML, "enriched.owl").status_code == 413
        rate.assert_not_awaited()

    def test_rate_gate(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,
        rate: AsyncMock,
        record: AsyncMock,
    ) -> None:
        rate.return_value = False
        client, _ = authed_client
        assert _post(client, ENRICHED_XML, "enriched.owl").status_code == 429
        assert [b.name for b in git.list_branches(PROJECT_ID)] == ["main"]
        record.assert_not_awaited()

    @pytest.mark.parametrize("role", ["suggester", "viewer", None])
    def test_role_gate(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,  # noqa: ARG002
        project: MagicMock,
        rate: AsyncMock,
        record: AsyncMock,  # noqa: ARG002
        role: str | None,
    ) -> None:
        project.user_role = role
        client, _ = authed_client
        assert _post(client, ENRICHED_XML, "enriched.owl").status_code == 403
        rate.assert_not_awaited()

    def test_non_turtle_project_is_refused(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,  # noqa: ARG002
        project: MagicMock,
        rate: AsyncMock,  # noqa: ARG002
        record: AsyncMock,  # noqa: ARG002
    ) -> None:
        project.git_ontology_path = "ontology.owl"
        client, _ = authed_client
        assert _post(client, ENRICHED_XML, "enriched.owl").status_code == 422

    def test_unknown_base_branch(
        self,
        authed_client: tuple[TestClient, AsyncMock],
        git: BareGitRepositoryService,  # noqa: ARG002
        rate: AsyncMock,  # noqa: ARG002
        record: AsyncMock,  # noqa: ARG002
    ) -> None:
        client, _ = authed_client
        assert _post(client, ENRICHED_XML, "enriched.owl", base="nope").status_code == 422


def test_requires_authentication(client: TestClient) -> None:
    response = client.post(URL, files={"file": ("d.ttl", ORIGINAL)})
    assert response.status_code == 401


@pytest.mark.usefixtures("project", "rate")
def test_draft_refuses_a_context_capable_format(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    record: AsyncMock,
) -> None:
    client, _ = authed_client
    context_free = b'{"@id":"urn:contract","urn:label":"Contract"}'
    response = client.post(
        URL, files={"file": ("draft.jsonld", context_free, "application/octet-stream")}
    )
    assert response.status_code == 422
    assert [branch.name for branch in git.list_branches(PROJECT_ID)] == ["main"]
    record.assert_not_awaited()


@pytest.mark.usefixtures("project", "rate")
def test_failed_draft_creation_keeps_preexisting_branch(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    record: AsyncMock,
) -> None:
    batch = UUID("12345678-1234-5678-1234-567812345678")
    branch_name = "draft/ai-12345678"
    git.create_branch(PROJECT_ID, branch_name, "main")
    client, _ = authed_client
    with patch("ontokit.api.routes.drafts.uuid4", return_value=batch):
        response = _post(client, ENRICHED_XML, "enriched.owl")
    assert response.status_code == 503
    assert branch_name in {b.name for b in git.list_branches(PROJECT_ID)}
    record.assert_not_awaited()


@pytest.mark.usefixtures("project", "rate")
def test_draft_request_limit_applies_before_multipart_parsing(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,  # noqa: ARG001
    record: AsyncMock,
) -> None:
    client, _ = authed_client
    # The application size limit should take precedence over malformed multipart.
    from ontokit.core.limits import MAX_TURTLE_PAYLOAD_BYTES

    response = client.post(
        URL,
        headers={
            "content-type": "multipart/form-data; boundary=test",
            "content-length": str(MAX_TURTLE_PAYLOAD_BYTES + 100_000),
        },
        content=b"not multipart",
    )
    assert response.status_code == 413
    record.assert_not_awaited()


@pytest.mark.usefixtures("project", "rate")
def test_draft_requires_a_supported_file_part_media_type(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,  # noqa: ARG001
    record: AsyncMock,
) -> None:
    client, _ = authed_client
    response = client.post(URL, files={"file": ("draft.owl", ENRICHED_XML, "image/png")})
    assert response.status_code == 415
    record.assert_not_awaited()


@pytest.mark.usefixtures("project", "rate")
def test_draft_base_requires_a_branch_name(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    record: AsyncMock,
) -> None:
    client, _ = authed_client
    sha = git.get_repository(PROJECT_ID).get_branch_commit_hash("main")
    response = _post(client, ENRICHED_XML, "enriched.owl", base=sha)
    assert response.status_code == 422
    record.assert_not_awaited()


@pytest.mark.parametrize("missing_pool", [True, False])
@pytest.mark.usefixtures("project")
def test_editor_draft_requires_available_rate_meter(
    authed_client: tuple[TestClient, AsyncMock],
    git: BareGitRepositoryService,
    record: AsyncMock,
    missing_pool: bool,
) -> None:
    meter = None if missing_pool else AsyncMock(incr=AsyncMock(side_effect=ConnectionError()))
    client, _ = authed_client
    with patch("ontokit.api.routes.drafts._get_redis", return_value=meter):
        response = _post(client, ENRICHED_XML, "enriched.owl")
    assert response.status_code == 503
    assert [b.name for b in git.list_branches(PROJECT_ID)] == ["main"]
    record.assert_not_awaited()
