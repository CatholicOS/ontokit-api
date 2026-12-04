"""Store and apply reviewer decisions on compare changes."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.models.compare_decision import DECISIONS, CompareDecision, CompareLedgerRevision
from ontokit.services.compare_service import (
    ChangeValue,
    CompareItem,
    DecisionMark,
    DecisionState,
    SupersededDecision,
    rdf_literal,
)

# Rows per upsert statement stay far below asyncpg's
# 32,767-parameter limit.
_UPSERT_CHUNK = 1_000
_PAGE_MARKS = {
    (decision, state): DecisionMark(decision, state=state)
    for decision in DECISIONS
    for state in ("current", "stale")
}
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


class DecisionIndex:
    """Current items and the sorted change IDs on each new declaration."""

    def __init__(self, items: Sequence[CompareItem]) -> None:
        self.items = {item.change_id: item for item in items}
        declarations = {
            item.entity.iri: item.change_id for item in items if item.change_type == "entity_added"
        }
        groups: dict[str, list[str]] = defaultdict(list)
        if declarations:
            for item in items:
                if (declaration := declarations.get(item.entity.iri)) is not None:
                    groups[declaration].append(item.change_id)
            for group in groups.values():
                group.sort()
        self._groups = groups

    def fingerprint(self, item: CompareItem) -> dict[str, list[str]]:
        return {dep: self._groups[dep] for dep in item.depends_on_ids}

    def state(
        self,
        change_id: str,
        fingerprint: dict[str, list[str]] | None,
        superseded_by: str | None,
    ) -> DecisionState:
        if superseded_by is not None:
            return "superseded"
        item = self.items.get(change_id)
        if item is not None and self.fingerprint(item) == (fingerprint or {}):
            return "current"
        return "stale"


def _details(decision: DecisionMark, mark: CompareDecision) -> DecisionMark:
    return replace(
        decision,
        edited_value=_value_from_json(mark.edited_value),
        comment=mark.comment,
        user_id=mark.user_id,
        updated_at=mark.updated_at.isoformat() if mark.updated_at else None,
    )


def _overlay(
    items: Sequence[CompareItem],
    states: dict[str, DecisionMark],
    replacements: dict[str, SupersededDecision],
) -> list[CompareItem]:
    return [
        replace(
            item, decision=states.get(item.change_id), supersedes=replacements.get(item.change_id)
        )
        if item.change_id in states or item.change_id in replacements
        else item
        for item in items
    ]


def _add_replacement(
    replacements: dict[str, SupersededDecision],
    target: str,
    change_id: str,
    decision: str,
    edited_value: dict[str, Any] | None,
) -> None:
    if decision != "pending":
        replacements[target] = SupersededDecision(
            change_id, decision, _value_from_json(edited_value)
        )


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
            select(
                CompareDecision.change_id,
                CompareDecision.decision,
                CompareDecision.dependency_fingerprint,
                CompareDecision.superseded_by,
                case(
                    (CompareDecision.superseded_by.is_not(None), CompareDecision.edited_value),
                ),
            )
            .where(
                CompareDecision.project_id == project_id,
                CompareDecision.base_ref == base_ref,
                CompareDecision.head_ref == head_ref,
            )
            .order_by(CompareDecision.updated_at, CompareDecision.change_id)
        )
        index = DecisionIndex(items)
        states: dict[str, DecisionMark] = {}
        replacements: dict[str, SupersededDecision] = {}
        for change_id, decision, fingerprint, replacement, edited in rows:
            if change_id in index.items:
                state = index.state(change_id, fingerprint, replacement)
                states[change_id] = (
                    _PAGE_MARKS[decision, state]
                    if replacement is None
                    else DecisionMark(decision, state=state, superseded_by=replacement)
                )
            if replacement in index.items:
                _add_replacement(replacements, replacement, change_id, decision, edited)
        return _overlay(items, states, replacements)

    @staticmethod
    def hydrate(items: list[CompareItem], marks: Sequence[CompareDecision]) -> list[CompareItem]:
        """Fill page mark details while retaining the full comparison's state overlay."""
        by_change = {mark.change_id: mark for mark in marks}
        return [
            replace(item, decision=_details(item.decision, mark))
            if item.decision is not None and (mark := by_change.get(item.change_id)) is not None
            else item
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
        items: Sequence[CompareItem],
        marks: Sequence[CompareDecision],
        _base_sha: str,
        _head_sha: str,
    ) -> list[CompareItem]:
        """Return the full decision overlay; the reviewed SHAs are no longer state inputs."""
        index = DecisionIndex(items)
        states: dict[str, DecisionMark] = {}
        replacements: dict[str, SupersededDecision] = {}
        for mark in sorted(marks, key=lambda row: (str(row.updated_at), row.change_id)):
            if mark.change_id in index.items:
                state = index.state(mark.change_id, mark.dependency_fingerprint, mark.superseded_by)
                decision = DecisionMark(
                    mark.decision, state=state, superseded_by=mark.superseded_by
                )
                states[mark.change_id] = _details(decision, mark)
            if mark.superseded_by is not None and mark.superseded_by in index.items:
                _add_replacement(
                    replacements,
                    mark.superseded_by,
                    mark.change_id,
                    mark.decision,
                    mark.edited_value,
                )
        return _overlay(items, states, replacements)

    async def supersede(
        self, project_id: UUID, base_ref: str, head_ref: str, change_id: str, replacement: str
    ) -> SupersededDecision | None:
        """Link an existing mark to a replacement in the caller's transaction."""
        result = await self._db.execute(
            update(CompareDecision)
            .where(
                CompareDecision.project_id == project_id,
                CompareDecision.base_ref == base_ref,
                CompareDecision.head_ref == head_ref,
                CompareDecision.change_id == change_id,
            )
            .values(superseded_by=replacement)
            .returning(CompareDecision.decision, CompareDecision.edited_value)
        )
        row = result.one_or_none()
        if row is None or row.decision == "pending":
            return None
        return SupersededDecision(change_id, row.decision, _value_from_json(row.edited_value))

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
        index = DecisionIndex(items)
        by_id = index.items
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
                "dependency_fingerprint": index.fingerprint(by_id[entry.change_id]),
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
                        "dependency_fingerprint": excluded.dependency_fingerprint,
                        "superseded_by": None,
                        "base_sha": excluded.base_sha,
                        "head_sha": excluded.head_sha,
                        "user_id": excluded.user_id,
                        "updated_at": func.now(),
                    },
                )
            )
        return len(values)
