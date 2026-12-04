"""Store and apply reviewer decisions on compare changes."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.models.compare_decision import DECISIONS, CompareDecision, CompareLedgerRevision
from ontokit.services.compare_service import ChangeValue, CompareItem, DecisionMark, rdf_literal

# Rows per upsert statement: 10 columns each stays far below asyncpg's
# 32,767-parameter limit.
_UPSERT_CHUNK = 1_000
_PAGE_MARKS = {decision: DecisionMark(decision) for decision in DECISIONS}
_EDITABLE_TYPES = frozenset(
    {
        "label_added",
        "label_changed",
        "definition_added",
        "definition_changed",
        "annotation_added",
        "annotation_changed",
    }
)


class DecisionError(ValueError):
    """A decision request does not fit the current comparison."""


@dataclass(frozen=True, slots=True)
class DecisionInput:
    change_id: str
    decision: str
    edited_value: str | None = None
    comment: str | None = None


def _edited(item: CompareItem, text: str) -> ChangeValue:
    after = item.after
    if item.change_type not in _EDITABLE_TYPES or after is None or after.kind != "literal":
        raise DecisionError(f"Change {item.change_id} has no literal value to edit")
    value = ChangeValue("literal", text, after.language, after.datatype)
    if rdf_literal(value).ill_typed:
        raise DecisionError(f"Change {item.change_id} has an invalid value for {after.datatype}")
    return value


def _value_json(value: ChangeValue | None) -> dict[str, Any] | None:
    if value is None:
        return None
    return {
        "kind": value.kind,
        "value": value.value,
        "language": value.language,
        "datatype": value.datatype,
    }


def _value_from_json(data: dict[str, Any] | None) -> ChangeValue | None:
    if not data:
        return None
    return ChangeValue(data["kind"], data["value"], data.get("language"), data.get("datatype"))


class CompareDecisionService:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def ledger_revision(self, project_id: UUID) -> int:
        return (
            await self._db.scalar(
                select(CompareLedgerRevision.generation).where(
                    CompareLedgerRevision.project_id == project_id
                )
            )
            or 0
        )

    async def apply_states(
        self, items: list[CompareItem], project_id: UUID, base_ref: str, head_ref: str
    ) -> list[CompareItem]:
        """Overlay only the small decision states needed for filtering and totals."""
        rows = await self._db.execute(
            select(CompareDecision.change_id, CompareDecision.decision).where(
                CompareDecision.project_id == project_id,
                CompareDecision.base_ref == base_ref,
                CompareDecision.head_ref == head_ref,
            )
        )
        states = {change_id: _PAGE_MARKS[decision] for change_id, decision in rows}
        return [
            replace(item, decision=mark) if (mark := states.get(item.change_id)) else item
            for item in items
        ]

    async def load(
        self,
        project_id: UUID,
        base_ref: str,
        head_ref: str,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        change_ids: Sequence[str] | None = None,
    ) -> list[CompareDecision]:
        if change_ids is not None and not change_ids:
            return []
        query = select(CompareDecision).where(
            CompareDecision.project_id == project_id,
            CompareDecision.base_ref == base_ref,
            CompareDecision.head_ref == head_ref,
        )
        if cursor is not None:
            query = query.where(CompareDecision.change_id > cursor)
        if limit is not None:
            query = query.order_by(CompareDecision.change_id).limit(limit)
        if change_ids is not None:
            query = query.where(CompareDecision.change_id.in_(change_ids))
        return list(await self._db.scalars(query.execution_options(populate_existing=True)))

    @staticmethod
    def apply(
        items: Sequence[CompareItem], marks: Sequence[CompareDecision], base_sha: str, head_sha: str
    ) -> list[CompareItem]:
        """Return items carrying their marks; items without one are returned as-is."""
        by_change = {mark.change_id: mark for mark in marks}
        merged: list[CompareItem] = []
        for item in items:
            mark = by_change.get(item.change_id)
            if mark is None:
                merged.append(item)
                continue
            decision = DecisionMark(
                decision=mark.decision,
                edited_value=_value_from_json(mark.edited_value),
                comment=mark.comment,
                user_id=mark.user_id,
                updated_at=mark.updated_at.isoformat() if mark.updated_at else None,
                stale=(mark.base_sha, mark.head_sha) != (base_sha, head_sha),
            )
            merged.append(replace(item, decision=decision))
        return merged

    @staticmethod
    def orphaned(items: Sequence[CompareItem], marks: Sequence[CompareDecision]) -> list[str]:
        """Return the change IDs of marks whose change no longer exists."""
        present = {item.change_id for item in items}
        return sorted(mark.change_id for mark in marks if mark.change_id not in present)

    async def upsert(
        self,
        *,
        project_id: UUID,
        base_ref: str,
        head_ref: str,
        base_sha: str,
        head_sha: str,
        items: Sequence[CompareItem],
        inputs: Sequence[DecisionInput],
        user_id: str,
    ) -> int:
        """Set marks for the given changes; every change must exist in ``items``."""
        by_id = {item.change_id: item for item in items}
        unknown = sorted({entry.change_id for entry in inputs} - by_id.keys())
        if unknown:
            shown = ", ".join(unknown[:5])
            raise DecisionError(f"{len(unknown)} change IDs are not in this comparison: {shown}")

        rows: dict[str, dict[str, Any]] = {}
        for entry in inputs:
            edited = None
            if entry.edited_value is not None:
                if entry.decision != "accepted":
                    raise DecisionError("An edited value can only be accepted")
                edited = _value_json(_edited(by_id[entry.change_id], entry.edited_value))
            # A later entry for the same change wins, as a repeated PUT would.
            rows[entry.change_id] = {
                "id": uuid4(),
                "project_id": project_id,
                "base_ref": base_ref,
                "head_ref": head_ref,
                "change_id": entry.change_id,
                "decision": entry.decision,
                "edited_value": edited,
                "comment": entry.comment,
                "base_sha": base_sha,
                "head_sha": head_sha,
                "user_id": user_id,
            }

        dialect = self._db.get_bind().dialect.name
        insert = pg_insert if dialect == "postgresql" else sqlite_insert
        values = [rows[change_id] for change_id in sorted(rows)]
        for start in range(0, len(values), _UPSERT_CHUNK):
            statement = insert(CompareDecision).values(values[start : start + _UPSERT_CHUNK])
            excluded = statement.excluded
            await self._db.execute(
                statement.on_conflict_do_update(
                    index_elements=["project_id", "base_ref", "head_ref", "change_id"],
                    set_={
                        "decision": excluded.decision,
                        "edited_value": excluded.edited_value,
                        "comment": excluded.comment,
                        "base_sha": excluded.base_sha,
                        "head_sha": excluded.head_sha,
                        "user_id": excluded.user_id,
                        "updated_at": func.now(),
                    },
                )
            )
        return len(values)
