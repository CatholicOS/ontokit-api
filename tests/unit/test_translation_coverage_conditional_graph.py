"""Exercise bulk translation coverage and explicit branch graph reads."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from rdflib import Graph, Literal, Namespace
from rdflib.namespace import RDFS

from ontokit.models.translation import TranslationRecord, hash_literal_value
from ontokit.services import translation_coverage
from ontokit.services.translation_annotations import (
    TranslationAnnotation,
    annotate,
    translation_record_digest,
)
from ontokit.services.translation_coverage import LabelValue, TranslationCoverageService

PROJECT_ID = uuid4()
BRANCH = "translations"
EX = Namespace("https://example.org/")
LABELS = [
    (str(EX.cat), str(RDFS.label), "en", "Cat"),
    (str(EX.dog), str(RDFS.label), "en", "Dog"),
]


@pytest.fixture
def thread_call(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    call = AsyncMock(side_effect=lambda operation: operation())
    monkeypatch.setattr(translation_coverage.asyncio, "to_thread", call)
    return call


@pytest.fixture
def db() -> AsyncMock:
    session = AsyncMock()
    session.scalar.return_value = None
    return session


@pytest.fixture
def git() -> Mock:
    service = Mock()
    service.get_repository.return_value.list_files.return_value = ["ontology.ttl"]
    service.get_file_from_branch.return_value = b""
    return service


def _translation(
    label: tuple[str, str, str, str], translated: str, state: str
) -> TranslationRecord:
    entity, predicate, _, source = label
    return TranslationRecord(
        id=uuid4(),
        entity_iri=entity,
        predicate=predicate,
        language="es",
        source_value_hash=hash_literal_value(source),
        translated_value_hash=hash_literal_value(translated),
        proposed_value=translated,
        state=state,
    )


def _bulk_results(
    labels: list[tuple[str, str, str, str]], records: list[TranslationRecord]
) -> list[Mock]:
    config_result = Mock()
    config_result.scalar_one_or_none.return_value = SimpleNamespace(language_tags=["es"])
    label_result = Mock()
    label_result.all.return_value = labels
    record_result = Mock()
    record_result.scalars.return_value.all.return_value = records
    jobs = Mock()
    jobs.scalars.return_value.all.return_value = []
    return [config_result, label_result, record_result, jobs]


async def test_conditional_graph_provisional_only(
    db: AsyncMock, git: Mock, thread_call: AsyncMock
) -> None:
    service = TranslationCoverageService(db, git)
    rows = _bulk_results(LABELS, [_translation(LABELS[0], "Gato", "provisional")])
    db.execute.side_effect = rows + rows[:3]

    coverage = await service.coverage(PROJECT_ID, BRANCH)
    missing = await service.missing_literals(PROJECT_ID, BRANCH)

    assert coverage["languages"] == [
        {"language": "es", "verified": 0, "provisional": 1, "pending": 0, "missing": 1, "total": 2}
    ]
    assert missing == [(LabelValue(*LABELS[1]), "es", ("Dog",))]
    git.get_repository.assert_not_called()
    db.scalar.assert_not_awaited()
    thread_call.assert_not_awaited()


@pytest.mark.parametrize("matching_digest", [True, False], ids=["matching", "mismatched"])
async def test_conditional_graph_mixed_records_check_digest(
    db: AsyncMock, git: Mock, thread_call: AsyncMock, matching_digest: bool
) -> None:
    service = TranslationCoverageService(db, git)
    verified = _translation(LABELS[0], "Gato", "verified")
    provisional = _translation(LABELS[1], "Perro", "provisional")
    graph = Graph()
    literal = Literal("Gato", lang="es")
    graph.add((EX.cat, RDFS.label, literal))
    annotate(
        graph,
        EX.cat,
        RDFS.label,
        literal,
        TranslationAnnotation(
            method="consensus",
            state="verified",
            created=datetime(2026, 12, 10, tzinfo=UTC),
            record_digest=translation_record_digest(verified if matching_digest else provisional),
        ),
    )
    git.get_file_from_branch.return_value = graph.serialize(format="turtle", encoding="utf-8")
    labels = [*LABELS, (str(EX.cat), str(RDFS.label), "es", "Gato")]
    rows = _bulk_results(labels, [verified, provisional])
    db.execute.side_effect = rows + rows[:3]

    coverage = await service.coverage(PROJECT_ID, BRANCH)
    assert thread_call.await_count == 1
    missing = await service.missing_literals(PROJECT_ID, BRANCH, language="es")

    assert coverage["languages"] == [
        {
            "language": "es",
            "verified": int(matching_digest),
            "provisional": 1,
            "pending": 0,
            "missing": int(not matching_digest),
            "total": 2,
        }
    ]
    assert missing == ([] if matching_digest else [(LabelValue(*LABELS[0]), "es", ("Cat", "Gato"))])
    assert thread_call.await_count == 2


async def test_conditional_graph_explicit_read_skips_coverage_queries(
    db: AsyncMock, git: Mock, thread_call: AsyncMock
) -> None:
    service = TranslationCoverageService(db, git)
    filename = "sources/current.ttl"
    db.scalar.return_value = SimpleNamespace(github_integration=None, source_file_path=filename)
    db.execute.side_effect = _bulk_results([], [])[:3]
    git.get_repository.return_value.list_files.return_value = ["ontology.ttl", "current.ttl"]
    git.get_file_from_branch.return_value = (
        b'<https://example.org/cat> <http://www.w3.org/2000/01/rdf-schema#label> "Cat"@en .'
    )

    graph = await service.branch_graph(PROJECT_ID, BRANCH)

    assert set(graph) == {(EX.cat, RDFS.label, Literal("Cat", lang="en"))}
    git.get_repository.return_value.list_files.assert_called_once_with(BRANCH)
    git.get_file_from_branch.assert_called_once_with(PROJECT_ID, BRANCH, "current.ttl")
    db.scalar.assert_awaited_once()
    db.execute.assert_not_awaited()
    thread_call.assert_awaited_once()
