"""Tests for statement-level AI origin on compare items."""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from rdflib import Graph, Literal, URIRef
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ontokit.models import AIProposedStatement, LLMGeneratedEntity
from ontokit.models.translation import TranslationRecord
from ontokit.services.compare_service import CompareItem, CompareResult, compare_graphs
from ontokit.services.statement_origin_service import (
    StatementOriginService,
    collect_translation_digests,
)
from ontokit.services.translation_annotations import (
    TranslationAnnotation,
    annotate,
    translation_record_digest,
)

PROJECT_ID = UUID("11111111-1111-1111-1111-111111111111")
OTHER_PROJECT = UUID("22222222-2222-2222-2222-222222222222")
EX = "http://example.org/onto#"
LABEL = "http://www.w3.org/2000/01/rdf-schema#label"

PREFIXES = """
@prefix : <http://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .
"""
BASE = (
    PREFIXES
    + """
:Contract a owl:Class ; rdfs:label "Contract"@en ; rdfs:comment "Old" .
:Party a owl:Class ; rdfs:label "Party"@en ; rdfs:seeAlso :Contract .
"""
)
HEAD = (
    PREFIXES
    + """
:Contract a owl:Class ; rdfs:label "Contract"@en ; rdfs:label "Contrato"@es ;
    rdfs:label "Contrat"@fr ; rdfs:comment "New" .
:Party a owl:Class ; rdfs:label "Party"@en ; rdfs:label "Parte"@es ;
    rdfs:label "Partei"@de .
:Lease a owl:Class ; rdfs:label "Lease"@en ; rdfs:subClassOf :Contract .
"""
)


def _graph(text: str) -> Graph:
    graph = Graph()
    graph.parse(data=text, format="turtle")
    return graph


@pytest.fixture
def result() -> CompareResult:
    return compare_graphs(_graph(BASE), _graph(HEAD))


@pytest.fixture
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://")
    for model in (AIProposedStatement, TranslationRecord, LLMGeneratedEntity):
        model.__table__.create(engine)  # type: ignore[attr-defined]
    with Session(engine) as db:
        yield db
    engine.dispose()


def _async(session: Session) -> AsyncMock:
    db = AsyncMock(spec=AsyncSession)
    db.scalars.side_effect = session.scalars
    db.execute.side_effect = session.execute
    db.get_bind.return_value = session.get_bind()
    db.add_all.side_effect = session.add_all
    db.flush.side_effect = session.flush
    return db


def _find(items: list[CompareItem], iri: str, change_type: str, language: str | None = None):
    (match,) = [
        i
        for i in items
        if i.entity.iri == EX + iri
        and i.change_type == change_type
        and (language is None or i.language == language)
    ]
    return match


async def _record(
    session: Session, items: list[CompareItem], *, branch: str = "draft", project=PROJECT_ID
) -> UUID:
    batch = uuid4()
    await StatementOriginService(_async(session)).record(
        project_id=project,
        batch_id=batch,
        branch=branch,
        items=items,
        source="draft_intake",
        user_id="u-1",
        model="m-1",
    )
    return batch


class TestTag:
    async def test_recorded_statements_read_ai_with_their_batch(
        self, session: Session, result: CompareResult
    ) -> None:
        spanish = _find(result.items, "Contract", "label_added", "es")
        comment = _find(result.items, "Contract", "annotation_changed")
        removed_edge = _find(result.items, "Party", "edge_removed")
        batch = await _record(session, [spanish, comment, removed_edge])

        tagged = await StatementOriginService(_async(session)).tag(
            PROJECT_ID, result, head_branch="draft"
        )

        by_id = {i.change_id: i for i in tagged}
        for item in (spanish, comment, removed_edge):
            assert (by_id[item.change_id].origin, by_id[item.change_id].batch_id) == (
                "ai",
                str(batch),
            )
        untouched = _find(tagged, "Contract", "label_added", "fr")
        assert (untouched.origin, untouched.batch_id) == ("human", None)
        # The cached result is never mutated.
        assert {i.origin for i in result.items} == {"human"}

    async def test_edited_value_reads_ai_edited_only_on_the_proposals_branch(
        self, session: Session, result: CompareResult
    ) -> None:
        proposal = _find(result.items, "Party", "label_added", "de")
        assert proposal.after is not None
        edited_head = HEAD.replace('"Partei"@de', '"Vertragspartei"@de')
        edited = compare_graphs(_graph(BASE), _graph(edited_head))
        batch = await _record(session, [proposal], branch="draft")
        service = StatementOriginService(_async(session))

        on_branch = await service.tag(PROJECT_ID, edited, head_branch="draft")
        item = _find(on_branch, "Party", "label_added", "de")
        assert (item.origin, item.batch_id) == ("ai_edited", str(batch))

        elsewhere = await service.tag(PROJECT_ID, edited, head_branch="main")
        assert _find(elsewhere, "Party", "label_added", "de").origin == "human"
        by_commit = await service.tag(PROJECT_ID, edited, head_branch=None)
        assert _find(by_commit, "Party", "label_added", "de").origin == "human"

    async def test_other_projects_rows_never_match(
        self, session: Session, result: CompareResult
    ) -> None:
        spanish = _find(result.items, "Contract", "label_added", "es")
        await _record(session, [spanish], project=OTHER_PROJECT)
        tagged = await StatementOriginService(_async(session)).tag(
            PROJECT_ID, result, head_branch="draft"
        )
        assert _find(tagged, "Contract", "label_added", "es").origin == "human"

    async def test_machine_translations_read_ai_unless_rejected(self, session: Session) -> None:
        head = _graph(HEAD)
        for value, language, state in (("Parte", "es", "verified"), ("Contrat", "fr", "rejected")):
            subject = EX + ("Party" if language == "es" else "Contract")
            record = TranslationRecord(
                project_id=PROJECT_ID,
                entity_iri=subject,
                predicate=LABEL,
                language=language.upper(),
                source_value="x",
                proposed_value=value,
                source_value_hash="a" * 64,
                translated_value_hash=value.ljust(64, "b"),
                model_name="mt",
                model_version="1",
                method="llm",
                score=0.9,
                state=state,
            )
            session.add(record)
            session.flush()
            annotate(
                head,
                URIRef(subject),
                URIRef(LABEL),
                Literal(value, lang=language),
                TranslationAnnotation(
                    "llm", state, datetime.now(UTC), translation_record_digest(record)
                ),
            )
        result = compare_graphs(_graph(BASE), head)
        collect_translation_digests(head, result)
        tagged = await StatementOriginService(_async(session)).tag(PROJECT_ID, result)
        assert _find(tagged, "Party", "label_added", "es").origin == "ai"
        assert _find(tagged, "Contract", "label_added", "fr").origin == "human"

    async def test_generated_entity_ledger_still_tags_new_classes(
        self, session: Session, result: CompareResult
    ) -> None:
        batch = uuid4()
        session.add(
            LLMGeneratedEntity(
                project_id=PROJECT_ID,
                branch="suggest/x",
                entity_iri=EX + "Lease",
                batch_id=batch,
                suggestion_type="children",
                focus_iri=EX + "Contract",
                label="Lease",
                definition=None,
                model="m",
                user_id="u",
            )
        )
        session.flush()
        tagged = await StatementOriginService(_async(session)).tag(PROJECT_ID, result)
        lease = [i for i in tagged if i.entity.iri == EX + "Lease"]
        assert {(i.origin, i.batch_id) for i in lease} == {("ai", str(batch))}

    async def test_statement_ledger_outranks_entity_ledger(
        self, session: Session, result: CompareResult
    ) -> None:
        parent = _find(result.items, "Lease", "parent_added")
        batch = await _record(session, [parent])
        entity_batch = uuid4()
        session.add(
            LLMGeneratedEntity(
                project_id=PROJECT_ID,
                branch="draft",
                entity_iri=parent.entity.iri,
                batch_id=entity_batch,
                suggestion_type="children",
                focus_iri=EX + "Contract",
                label="Lease",
                model="m",
                user_id="u",
            )
        )
        session.flush()
        tagged = await StatementOriginService(_async(session)).tag(
            PROJECT_ID, result, head_branch="draft"
        )
        assert _find(tagged, "Lease", "entity_added").batch_id == str(entity_batch)
        assert _find(tagged, "Lease", "parent_added").batch_id == str(batch)


class TestRecordAndPurge:
    async def test_changed_items_record_both_sides(
        self, session: Session, result: CompareResult
    ) -> None:
        comment = _find(result.items, "Contract", "annotation_changed")
        await _record(session, [comment])
        rows = list(session.scalars(select(AIProposedStatement)))
        assert sorted((r.action, r.object_value) for r in rows) == [
            ("add", "New"),
            ("remove", "Old"),
        ]
        assert {r.source for r in rows} == {"draft_intake"}

    async def test_anonymous_axioms_are_recorded_and_tagged(self, session: Session) -> None:
        head = _graph(
            PREFIXES
            + ":A a owl:Class . :B a owl:Class .\n"
            + "[] a owl:AllDisjointClasses ; owl:members ( :A :B ) .\n"
        )
        base = _graph(PREFIXES + ":A a owl:Class . :B a owl:Class .\n")
        items = compare_graphs(base, head).items
        assert [i.change_type for i in items] == ["axiom_added"]
        batch = await _record(session, items)
        (row,) = list(session.scalars(select(AIProposedStatement)))
        assert (row.subject, row.predicate, row.action) == (items[0].entity.iri, "", "add")
        (tagged,) = await StatementOriginService(_async(session)).tag(
            PROJECT_ID, CompareResult(items), head_branch="draft"
        )
        assert (tagged.origin, tagged.batch_id) == ("ai", str(batch))

    async def test_purge_uses_the_callers_transaction(self) -> None:
        db = AsyncMock(spec=AsyncSession)
        db.execute.return_value = MagicMock(rowcount=4)
        assert await StatementOriginService(db).purge_older_than(30) == 4
        db.commit.assert_not_called()


MIGRATION = (
    Path(__file__).parents[2]
    / "alembic"
    / "versions"
    / "c0m1p2a3r4e5_add_ai_proposed_statements.py"
)


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ai_statements_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestMigrationContract:
    def test_upgrade_matches_the_model(self) -> None:
        module = _load_migration()
        assert (module.revision, module.down_revision) == ("c0m1p2a3r4e5", "l0m1n2o3p4q5")
        module.op = fake_op = MagicMock()
        module.upgrade()

        (create,) = fake_op.create_table.call_args_list
        assert create.args[0] == "ai_proposed_statements"
        columns = {c.name for c in create.args[1:] if hasattr(c, "nullable")}
        assert columns == set(AIProposedStatement.__table__.columns.keys())
        migrated = {c.args[0]: c.args[2] for c in fake_op.create_index.call_args_list}
        modeled = {
            index.name: [col.name for col in index.columns]
            for index in AIProposedStatement.__table__.indexes
        }
        assert migrated == modeled
        assert fake_op.execute.call_args_list[0].args[0].startswith("SET LOCAL lock_timeout")

    def test_downgrade_drops_indexes_then_table(self) -> None:
        module = _load_migration()
        module.op = fake_op = MagicMock()
        module.downgrade()
        dropped = [c.args[0] for c in fake_op.drop_index.call_args_list]
        assert set(dropped) == {i.name for i in AIProposedStatement.__table__.indexes}
        fake_op.drop_table.assert_called_once_with("ai_proposed_statements")
        names = [entry[0] for entry in fake_op.mock_calls]
        assert names.index("drop_table") > max(
            i for i, name in enumerate(names) if name == "drop_index"
        )


async def test_same_statement_on_another_branch_does_not_inherit_batch(
    session: Session, result: CompareResult
) -> None:
    item = _find(result.items, "Contract", "label_added", "es")
    first = await _record(session, [item], branch="draft/first")
    await _record(session, [item], branch="draft/second")
    service = StatementOriginService(_async(session))

    own = _find(
        await service.tag(PROJECT_ID, result, head_branch="draft/first"),
        "Contract",
        "label_added",
        "es",
    )
    assert (own.origin, own.batch_id) == ("ai", str(first))
    human = _find(
        await service.tag(PROJECT_ID, result, head_branch="main"), "Contract", "label_added", "es"
    )
    assert (human.origin, human.batch_id) == ("human", None)


async def test_added_parent_is_human_when_ai_parent_remains(session: Session) -> None:
    base = _graph(PREFIXES + ":A a owl:Class .")
    draft = _graph(PREFIXES + ":A a owl:Class ; rdfs:subClassOf :B .")
    expanded = _graph(PREFIXES + ":A a owl:Class ; rdfs:subClassOf :B, :C .")
    await _record(session, compare_graphs(base, draft).items)

    tagged = await StatementOriginService(_async(session)).tag(
        PROJECT_ID, compare_graphs(base, expanded), head_branch="draft"
    )
    assert {item.after.value: item.origin for item in tagged if item.after is not None} == {
        EX + "B": "ai",
        EX + "C": "human",
    }


async def test_uncommitted_translation_does_not_tag_human_text(
    session: Session, result: CompareResult
) -> None:
    session.add(
        TranslationRecord(
            project_id=PROJECT_ID,
            entity_iri=EX + "Party",
            predicate=LABEL,
            language="es",
            source_value="Party",
            proposed_value="Parte",
            source_value_hash="a" * 64,
            translated_value_hash="b" * 64,
            model_name="mt",
            model_version="1",
            method="llm",
            score=0.9,
            state="provisional",
        )
    )
    session.flush()
    tagged = await StatementOriginService(_async(session)).tag(PROJECT_ID, result)
    item = _find(tagged, "Party", "label_added", "es")
    assert (item.origin, item.batch_id) == ("human", None)


async def test_reviewer_authored_parent_is_human_when_it_replaces_an_ai_proposal(
    session: Session, result: CompareResult
) -> None:
    proposal = _find(result.items, "Lease", "parent_added")
    await _record(session, [proposal])
    revised = compare_graphs(
        _graph(BASE), _graph(HEAD.replace("rdfs:subClassOf :Contract", "rdfs:subClassOf :Party"))
    )
    replacement = _find(revised.items, "Lease", "parent_added")
    service = StatementOriginService(_async(session))
    await service.record(
        project_id=PROJECT_ID,
        batch_id=uuid4(),
        branch="draft",
        items=[replacement],
        source="compare_reparent",
        user_id="reviewer",
    )
    tagged = await service.tag(PROJECT_ID, revised, head_branch="draft")
    item = _find(tagged, "Lease", "parent_added")
    assert (item.origin, item.batch_id) == ("human", None)
