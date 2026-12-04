"""Tag compare items with the AI origin of each changed statement.

Three ledgers say where AI content came from, checked in this order:

1. ``ai_proposed_statements``: statements an AI run proposed (draft intake and
   later writers). An exact statement match on the named head branch reads
   ``ai``. A reviewer-authored reparent link reads ``human``. An unambiguous
   replacement of a single AI proposal in the same statement slot reads ``ai_edited``.
2. ``translation_records``: machine translations. An added literal with a
   matching committed annotation and non-rejected record reads ``ai``.
3. ``llm_generated_entities``: generated classes. The entity's creation and
   the changes that depend on it carry its origin (see ``apply_origins``).

Everything else stays ``human``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from rdflib import Graph, Literal, URIRef
from rdflib.namespace import OWL, RDF
from sqlalchemy import CursorResult, String, any_, bindparam, delete, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from ontokit.models.ai_proposed_statement import AIProposedStatement
from ontokit.models.translation import TranslationRecord
from ontokit.services.ai_origin_service import AIOriginService
from ontokit.services.compare_service import (
    CompareItem,
    CompareResult,
    StatementSlot,
    apply_origins,
    statement_hash,
)
from ontokit.services.translation_annotations import ONTOKIT_TRANSLATION, translation_record_digest


def collect_translation_digests(graph: Graph, result: CompareResult) -> None:
    """Keep committed provenance alongside the immutable comparison in the cache."""
    annotations: dict[tuple[str, str, str, str], set[str]] = defaultdict(set)
    for axiom, digest in graph.subject_objects(ONTOKIT_TRANSLATION.recordDigest):
        if not isinstance(digest, Literal) or (axiom, RDF.type, OWL.Axiom) not in graph:
            continue
        subject = graph.value(axiom, OWL.annotatedSource)
        predicate = graph.value(axiom, OWL.annotatedProperty)
        value = graph.value(axiom, OWL.annotatedTarget)
        if (
            isinstance(subject, URIRef)
            and isinstance(predicate, URIRef)
            and isinstance(value, Literal)
            and value.language
        ):
            annotations[str(subject), str(predicate), value.language.lower(), str(value)].add(
                str(digest)
            )

    if not annotations:
        return
    for item in result.items:
        after = item.after
        if after is None or after.kind != "literal" or after.language is None:
            continue
        digests = annotations.get((item.entity.iri, item.property, after.language, after.value))
        if digests and len(digests) == 1:
            (digest_text,) = digests
            result.translation_digests[item.change_id] = digest_text


def _item_statement(item: CompareItem) -> tuple[str, str] | None:
    """Return the item's (action, statement hash)."""
    action, value = ("add", item.after) if item.after is not None else ("remove", item.before)
    if value is None:
        return None
    digest = statement_hash(
        item.entity.iri, item.property, value.kind, value.value, value.language, value.datatype
    )
    return action, digest


COMPARE_REPARENT_SOURCE = "compare_reparent"


class StatementOriginService:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    def _in(self, column: Any, values: list[str], name: str) -> ColumnElement[bool]:
        if self._db.get_bind().dialect.name == "postgresql":
            # One array bind stays below asyncpg's parameter limit on large drafts.
            return cast(ColumnElement[bool], column == any_(bindparam(name, values, ARRAY(String))))
        return cast(ColumnElement[bool], column.in_(values))

    async def tag(
        self, project_id: UUID, result: CompareResult, *, head_branch: str | None = None
    ) -> list[CompareItem]:
        """Return the result's items with origin and batch set from the ledgers."""
        items = result.items
        if not items:
            return items
        exact: dict[tuple[str, str], UUID | None] = {}
        slots: dict[StatementSlot, tuple[str, UUID] | None] = {}
        if head_branch is not None:
            subjects = sorted({i.entity.iri for i in items})
            rows = await self._db.execute(
                select(
                    AIProposedStatement.action,
                    AIProposedStatement.statement_hash,
                    AIProposedStatement.batch_id,
                    AIProposedStatement.source,
                    AIProposedStatement.subject,
                    AIProposedStatement.predicate,
                    AIProposedStatement.object_kind,
                    AIProposedStatement.language,
                    AIProposedStatement.datatype,
                )
                .where(
                    AIProposedStatement.project_id == project_id,
                    AIProposedStatement.branch == head_branch,
                    self._in(AIProposedStatement.subject, subjects, "statement_subjects"),
                )
                .order_by(AIProposedStatement.created_at, AIProposedStatement.id)
            )
            # Ascending order: the newest proposal for a key wins.
            for action, digest, batch, source, subject, predicate, kind, language, datatype in rows:
                is_review = source == COMPARE_REPARENT_SOURCE
                exact[action, digest] = None if is_review else batch
                if action == "add" and not is_review:
                    slot = subject, predicate, kind, language, datatype
                    previous = slots.get(slot, (digest, batch))
                    slots[slot] = (digest, batch) if previous and previous[0] == digest else None

        translated: set[tuple[str, str, str, str, str]] = set()
        literal_subjects = sorted(
            {i.entity.iri for i in items if i.change_id in result.translation_digests}
        )
        if literal_subjects:
            records = await self._db.scalars(
                select(TranslationRecord).where(
                    TranslationRecord.project_id == project_id,
                    TranslationRecord.state != "rejected",
                    self._in(
                        TranslationRecord.entity_iri, literal_subjects, "translation_subjects"
                    ),
                )
            )
            for record in records:
                if record.proposed_value is not None:
                    translated.add(
                        (
                            record.entity_iri,
                            record.predicate,
                            record.language.lower(),
                            record.proposed_value,
                            translation_record_digest(record),
                        )
                    )

        resolved_entities: dict[str, dict[str, str | None]] = {}
        if result.added_entities:
            resolved_entities = await AIOriginService(self._db).resolve(
                project_id, result.added_entities
            )
        fallback = apply_origins(items, resolved_entities) if resolved_entities else items

        tagged: list[CompareItem] = []
        for item, entity_tagged in zip(items, fallback, strict=True):
            key = _item_statement(item)
            if key is not None and key in exact:
                batch = exact[key]
                tagged.append(
                    replace(item, origin="ai", batch_id=str(batch)) if batch is not None else item
                )
                continue
            after = item.after
            if key is not None and key[0] == "add" and after is not None:
                slot = item.entity.iri, item.property, after.kind, after.language, after.datatype
                candidate = slots.get(slot)
                if candidate is not None and slot not in result.multi_valued_slots:
                    tagged.append(replace(item, origin="ai_edited", batch_id=str(candidate[1])))
                    continue
                if after.kind == "literal" and after.language is not None:
                    digest = result.translation_digests.get(item.change_id)
                    fact = (item.entity.iri, item.property, after.language, after.value)
                    if digest is not None and (*fact, digest) in translated:
                        tagged.append(replace(item, origin="ai", batch_id=None))
                        continue
            tagged.append(entity_tagged)
        return tagged

    async def record(
        self,
        *,
        project_id: UUID,
        batch_id: UUID,
        branch: str,
        items: Sequence[CompareItem],
        source: str,
        user_id: str,
        model: str | None = None,
    ) -> int:
        """Write one ledger row per statement the items add or remove.

        A ``*_changed`` item records both the removed and the added value.
        Anonymous axioms use the synthetic subject from their compare item.
        """
        rows: list[AIProposedStatement] = []
        for item in items:
            for action, value in (("remove", item.before), ("add", item.after)):
                if value is None:
                    continue
                rows.append(
                    AIProposedStatement(
                        project_id=project_id,
                        batch_id=batch_id,
                        branch=branch,
                        action=action,
                        subject=item.entity.iri,
                        predicate=item.property,
                        object_kind=value.kind,
                        object_value=value.value,
                        language=value.language,
                        datatype=value.datatype,
                        statement_hash=statement_hash(
                            item.entity.iri,
                            item.property,
                            value.kind,
                            value.value,
                            value.language,
                            value.datatype,
                        ),
                        source=source,
                        model=model,
                        user_id=user_id,
                    )
                )
        self._db.add_all(rows)
        await self._db.flush()
        return len(rows)

    async def purge_older_than(self, days: int) -> int:
        """Delete expired statement proposals in the caller's transaction."""
        cutoff = datetime.now(UTC) - timedelta(days=days)
        result = await self._db.execute(
            delete(AIProposedStatement).where(AIProposedStatement.created_at < cutoff)
        )
        return cast(CursorResult[Any], result).rowcount
