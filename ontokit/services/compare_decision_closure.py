"""Plan explicit marks and the changes that must be decided with them."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass

from rdflib import RDFS

from ontokit.services.compare_decision_service import DecisionError, DecisionInput
from ontokit.services.compare_parents import (
    SUBCLASS,
    ReviewOrphan,
    ReviewParents,
    current_marks,
    eligible_changes,
)
from ontokit.services.compare_service import (
    CompareHierarchy,
    CompareItem,
    HierarchyKind,
)


@dataclass(slots=True)
class DecisionPlan:
    inputs: dict[str, DecisionInput]
    closure: list[CompareItem]
    reverses_rejections: list[CompareItem]
    overrides_acceptances: list[CompareItem]
    will_overwrite: int
    multi_parent_entities: int
    orphans: list[ReviewOrphan]
    acceptance_orphans: set[str]
    preview_only: list[CompareItem]


class SupersededChangeError(DecisionError):
    def __init__(self, item: CompareItem) -> None:
        super().__init__("The change was superseded")
        self.change_id = item.change_id
        self.superseded_by = item.decision.superseded_by if item.decision else None


def current_decision(item: CompareItem) -> str | None:
    return item.decision.decision if item.decision is not None else None


def _dependencies(item: CompareItem) -> tuple[str, ...]:
    if item.depends_on_ids:
        return item.depends_on_ids
    return (item.depends_on,) if item.depends_on else ()


def plan_decisions(
    items: Sequence[CompareItem],
    hierarchy: CompareHierarchy,
    selected: Sequence[DecisionInput],
) -> DecisionPlan:
    """Expand a selection without changing items or stored marks."""
    by_id = {item.change_id: item for item in items}
    inputs = {entry.change_id: entry for entry in selected}
    unknown = sorted(inputs.keys() - by_id.keys())
    if unknown:
        shown = ", ".join(unknown[:5])
        raise DecisionError(f"{len(unknown)} change IDs are not in this comparison: {shown}")

    for change_id in inputs:
        item = by_id[change_id]
        if item.decision is not None and item.decision.state == "superseded":
            raise SupersededChangeError(item)

    dependents: dict[str, list[str]] = defaultdict(list)
    if any(entry.decision == "rejected" for entry in inputs.values()):
        for item in items:
            for dependency in _dependencies(item):
                dependents[dependency].append(item.change_id)

    removed_entities = {
        by_id[entry.change_id].entity.iri: entry.change_id
        for entry in inputs.values()
        if entry.decision == "accepted" and by_id[entry.change_id].change_type == "entity_removed"
    }
    owned_removals: dict[str, list[str]] = defaultdict(list)
    if removed_entities:
        for item in items:
            declaration_id = removed_entities.get(item.entity.iri)
            if (
                declaration_id is not None
                and item.change_id != declaration_id
                and item.before is not None
                and item.after is None
                and (item.decision is None or item.decision.state != "superseded")
            ):
                owned_removals[declaration_id].append(item.change_id)

    pending = deque(inputs.values())
    required = {change_id: entry.decision for change_id, entry in inputs.items()}
    expanded_moves: set[tuple[HierarchyKind, str, str]] = set()
    closure: list[CompareItem] = []
    preview_only: dict[str, CompareItem] = {}
    reverses: dict[str, CompareItem] = {}
    overrides: dict[str, CompareItem] = {}

    def require(change_id: str, decision: str) -> None:
        existing = required.get(change_id)
        if existing is not None:
            if existing != decision:
                raise DecisionError("Conflicting decisions in the same move or dependency group")
            return
        required[change_id] = decision
        entry = DecisionInput(change_id, decision)
        pending.append(entry)
        item = by_id[change_id]
        mark = item.decision
        if mark is not None and mark.state == "superseded":
            if decision == "rejected" and change_id not in hierarchy.move_changes:
                return
            raise SupersededChangeError(item)
        if mark is None or mark.decision != decision or mark.state != "current":
            inputs[change_id] = entry
            closure.append(item)

    while pending:
        entry = pending.popleft()
        change_id, decision = entry.change_id, entry.decision
        item = by_id[change_id]
        if (kind := hierarchy.move_changes.get(change_id)) is not None:
            move = hierarchy.moves[kind, item.entity.iri]
            group = (kind, move.iri, decision)
            if group not in expanded_moves:
                expanded_moves.add(group)
                for other in move.change_ids:
                    require(other, decision)

        if decision == "accepted":
            for dependency in (*_dependencies(item), *owned_removals.get(change_id, ())):
                required_item = by_id[dependency]
                if current_decision(required_item) == "rejected":
                    reverses[dependency] = required_item
                require(dependency, decision)
        elif decision == "rejected" and item.change_type == "entity_added":
            for dependent in dependents.get(change_id, ()):
                affected = by_id[dependent]
                property_node = hierarchy.nodes.get(("property", affected.property))
                if (
                    dependent not in required
                    and affected.entity.iri != item.entity.iri
                    and affected.after is not None
                    and affected.after.kind == "iri"
                    and affected.after.value == item.entity.iri
                    and (
                        affected.property == str(RDFS.seeAlso)
                        or (
                            property_node is not None
                            and property_node.entity.type == "object_property"
                        )
                    )
                ):
                    if (
                        affected.decision is None
                        or affected.decision.state == "current"
                        and affected.decision.decision != "rejected"
                    ):
                        preview_only[dependent] = affected
                    continue
                require(dependent, decision)
                if dependent in inputs and current_decision(affected) == "accepted":
                    overrides[dependent] = affected

    shared_entities: set[str] = set()
    for entry in selected:
        iri = by_id[entry.change_id].entity.iri
        for kind_name in ("class", "property"):
            node = hierarchy.nodes.get((kind_name, iri))
            if node is not None and len(node.head_parents or ()) > 1:
                shared_entities.add(iri)
    orphans: list[ReviewOrphan] = []
    acceptance_orphans: set[str] = set()
    rejected = [
        by_id[change_id]
        for change_id, entry in inputs.items()
        if entry.decision == "rejected"
        and (
            by_id[change_id].change_type == "entity_added" or by_id[change_id].property == SUBCLASS
        )
    ]
    accepting_classes = {
        by_id[change_id].entity.iri
        for change_id, decision in required.items()
        if decision == "accepted"
        and by_id[change_id].change_type == "entity_added"
        and by_id[change_id].entity.type == "class"
    }
    if rejected or accepting_classes:
        parents = ReviewParents(items, hierarchy)
        before = current_marks(items)
        after = before | {change_id: entry.decision for change_id, entry in inputs.items()}
        orphan_iris = parents.orphaned_by_rejection(before, after, rejected)
        if accepting_classes:
            eligibility = eligible_changes(
                items,
                hierarchy,
                {change_id for change_id, value in after.items() if value == "accepted"},
                parents,
            )
            acceptance_orphans = accepting_classes & eligibility.needs_parent
        orphans = [parents.describe(iri, after) for iri in sorted(orphan_iris | acceptance_orphans)]

    return DecisionPlan(
        inputs=inputs,
        closure=closure,
        reverses_rejections=list(reverses.values()),
        overrides_acceptances=list(overrides.values()),
        will_overwrite=sum(
            current_decision(by_id[change_id]) in ("accepted", "rejected") for change_id in inputs
        ),
        multi_parent_entities=len(shared_entities),
        orphans=orphans,
        acceptance_orphans=acceptance_orphans,
        preview_only=[item for change_id, item in preview_only.items() if change_id not in inputs],
    )
