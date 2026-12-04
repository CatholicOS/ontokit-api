"""Tag compare items with the AI origin of each changed statement.

Three ledgers say where AI content came from, checked in this order:

1. ``ai_proposed_statements``: statements an AI run proposed (draft intake and
   later writers). An exact statement match reads ``ai``. An added value on a
   slot (subject, predicate, language) the AI proposed on the head branch, but
   with different text, reads ``ai_edited``.
2. ``translation_records``: machine translations. An added literal equal to a
   non-rejected record's proposed value reads ``ai``.
3. ``llm_generated_entities``: generated classes. The entity's creation and
   the changes that depend on it carry its origin (see ``apply_origins``).

Everything else stays ``human``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import CursorResult, String, any_, bindparam, delete, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from ontokit.models.ai_proposed_statement import AIProposedStatement
from ontokit.models.translation import TranslationRecord
from ontokit.services.ai_origin_service import AIOriginService
from ontokit.services.compare_service import (
    AXIOM_IRI_PREFIX,
    CompareItem,
    CompareResult,
    apply_origins,
    statement_hash,
)

_Slot = tuple[str, str, str | None]


def _item_statement(item: CompareItem) -> tuple[str, str] | None:
    """Return the item's (action, statement hash), or None for anonymous axioms."""
    if item.entity.iri.startswith(AXIOM_IRI_PREFIX):
        return None
    action, value = ("add", item.after) if item.after is not None else ("remove", item.before)
    if value is None:
        return None
    digest = statement_hash(
        item.entity.iri, item.property, value.kind, value.value, value.language, value.datatype
    )
    return action, digest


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
        subjects = sorted(
            {i.entity.iri for i in items if not i.entity.iri.startswith(AXIOM_IRI_PREFIX)}
        )

        exact: dict[tuple[str, str], AIProposedStatement] = {}
        slots: dict[_Slot, AIProposedStatement] = {}
        if subjects:
            rows = await self._db.scalars(
                select(AIProposedStatement)
                .where(
                    AIProposedStatement.project_id == project_id,
                    self._in(AIProposedStatement.subject, subjects, "statement_subjects"),
                )
                .order_by(AIProposedStatement.created_at, AIProposedStatement.id)
            )
            # Ascending order: the newest proposal for a key wins.
            for row in rows:
                exact[(row.action, row.statement_hash)] = row
                if row.action == "add" and head_branch is not None and row.branch == head_branch:
                    slots[(row.subject, row.predicate, row.language)] = row

        translated: set[tuple[str, str, str, str]] = set()
        literal_subjects = sorted(
            {i.entity.iri for i in items if i.after is not None and i.after.kind == "literal"}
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
                        )
                    )

        resolved_entities: dict[str, dict[str, str | None]] = {}
        if result.added_entities:
            resolved_entities = await AIOriginService(self._db).resolve(
                project_id, result.added_entities
            )
        fallback = apply_origins(items, resolved_entities)

        tagged: list[CompareItem] = []
        for item, entity_tagged in zip(items, fallback, strict=True):
            key = _item_statement(item)
            proposal = exact.get(key) if key is not None else None
            if proposal is not None:
                tagged.append(replace(item, origin="ai", batch_id=str(proposal.batch_id)))
                continue
            after = item.after
            if key is not None and key[0] == "add" and after is not None:
                slot_row = slots.get((item.entity.iri, item.property, item.language))
                if slot_row is not None:
                    tagged.append(
                        replace(item, origin="ai_edited", batch_id=str(slot_row.batch_id))
                    )
                    continue
                if after.kind == "literal" and after.language is not None:
                    fact = (item.entity.iri, item.property, after.language, after.value)
                    if fact in translated:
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
        Anonymous axioms are skipped: their identity is a hash of their content,
        which the compare items already carry.
        """
        rows: list[AIProposedStatement] = []
        for item in items:
            if item.entity.iri.startswith(AXIOM_IRI_PREFIX):
                continue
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
