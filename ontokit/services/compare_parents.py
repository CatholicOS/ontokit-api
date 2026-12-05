"""Evaluate named class parents against a proposed or materializable review."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from rdflib import RDFS

from ontokit.services.compare_service import CompareHierarchy, CompareItem

SUBCLASS = str(RDFS.subClassOf)


def current_marks(items: Iterable[CompareItem]) -> dict[str, str]:
    return {
        item.change_id: (
            item.decision.decision if item.decision.state == "current" else "superseded"
        )
        for item in items
        if item.decision is not None and item.decision.state != "stale"
    }


@dataclass(frozen=True, slots=True)
class SuggestedParent:
    iri: str
    label: str
    reason: str


@dataclass(frozen=True, slots=True)
class ReviewOrphan:
    iri: str
    label: str
    change_ids: tuple[str, ...]
    added_in_draft: bool
    descendant_count: int
    surviving_parents: tuple[str, ...]
    suggested_parents: tuple[SuggestedParent, ...]


class ReviewParents:
    def __init__(self, items: Sequence[CompareItem], hierarchy: CompareHierarchy) -> None:
        self.nodes = {iri: node for (kind, iri), node in hierarchy.nodes.items() if kind == "class"}
        self.added: dict[str, str] = {}
        self.removed: dict[str, str] = {}
        self.items: dict[str, list[CompareItem]] = defaultdict(list)
        self.additions: dict[tuple[str, str], str] = {}
        self.removals: dict[tuple[str, str], str] = {}
        for item in items:
            iri = item.entity.iri
            if iri not in self.nodes:
                continue
            self.items[iri].append(item)
            if item.entity.type == "class":
                if item.change_type == "entity_added":
                    self.added[iri] = item.change_id
                elif item.change_type == "entity_removed":
                    self.removed[iri] = item.change_id
            if item.property == SUBCLASS:
                if item.after is not None and item.after.kind == "iri":
                    self.additions[iri, item.after.value] = item.change_id
                if item.before is not None and item.before.kind == "iri":
                    self.removals[iri, item.before.value] = item.change_id
        self.children: dict[str, set[str]] = defaultdict(set)
        self.draft_children: dict[str, list[str]] = defaultdict(list)
        for iri, node in self.nodes.items():
            for parent in node.base_parents or ():
                self.children[parent].add(iri)
            for parent in node.head_parents or ():
                self.children[parent].add(iri)
                self.draft_children[parent].append(iri)

    def available(self, iri: str, marks: Mapping[str, str], *, accepted_only: bool = False) -> bool:
        if iri not in self.nodes or marks.get(self.removed.get(iri, "")) == "accepted":
            return False
        declaration = self.added.get(iri)
        if declaration is None:
            return True
        decision = marks.get(declaration)
        return (
            decision == "accepted" if accepted_only else decision not in ("rejected", "superseded")
        )

    def replacement_target(self, iri: str, marks: Mapping[str, str]) -> bool:
        node = self.nodes.get(iri)
        return (
            node is not None
            and node.head_parents is not None
            and iri not in self.removed
            and self.available(iri, marks)
        )

    def sources(
        self, iri: str, marks: Mapping[str, str], *, accepted_only: bool = False
    ) -> set[str]:
        """Preserve base links unless removed, and include eligible proposed links."""
        node = self.nodes[iri]
        parents = {
            parent
            for parent in node.base_parents or ()
            if marks.get(self.removals.get((iri, parent), "")) != "accepted"
        }
        new_parents = set(node.head_parents or ()).difference(node.base_parents or ())
        for parent in new_parents:
            decision = marks.get(self.additions.get((iri, parent), ""))
            if decision == "accepted" or (
                not accepted_only and decision not in ("rejected", "superseded")
            ):
                parents.add(parent)
        return {
            parent
            for parent in parents
            if self.available(parent, marks, accepted_only=accepted_only)
        }

    def descendants(self, iris: Iterable[str], *, added_only: bool = False) -> set[str]:
        roots = set(iris)
        seen = set(roots)
        pending = list(roots)
        while pending:
            for child in self.draft_children.get(pending.pop(), []):
                if child not in seen and (not added_only or child in self.added):
                    seen.add(child)
                    pending.append(child)
        return seen - roots

    def would_cycle(
        self, child: str, parent: str, marks: Mapping[str, str], replacements: Mapping[str, str]
    ) -> bool:
        """Check paths in both the draft and the prospective reviewed hierarchy."""
        for draft in (True, False):
            pending = [parent]
            seen: set[str] = set()
            while pending:
                iri = pending.pop()
                if iri == child:
                    return True
                if iri not in seen:
                    seen.add(iri)
                    pending.extend(
                        (self.nodes[iri].head_parents or ()) if draft else self.sources(iri, marks)
                    )
                    if iri in replacements:
                        pending.append(replacements[iri])
        return False

    def describe(self, iri: str, marks: Mapping[str, str]) -> ReviewOrphan:
        node = self.nodes[iri]
        rejected_parents = [
            parent
            for parent in sorted(set(node.head_parents or ()) | set(node.base_parents or ()))
            if not self.available(parent, marks)
            or marks.get(self.additions.get((iri, parent), "")) == "rejected"
        ]
        suggestions: dict[str, SuggestedParent] = {}
        for parents, reason in (
            (
                sorted(
                    {
                        ancestor
                        for parent in rejected_parents
                        for ancestor in (self.nodes[parent].head_parents or ())
                    }
                ),
                "parent of the rejected class",
            ),
            (node.base_parents or (), "parent in the base ontology"),
        ):
            for parent in parents:
                if (
                    parent not in suggestions
                    and self.replacement_target(parent, marks)
                    and not self.would_cycle(iri, parent, marks, {})
                ):
                    suggestions[parent] = SuggestedParent(
                        parent, self.nodes[parent].entity.label, reason
                    )
        return ReviewOrphan(
            iri=iri,
            label=node.entity.label,
            change_ids=tuple(item.change_id for item in self.items.get(iri, ())),
            added_in_draft=iri in self.added,
            descendant_count=len(self.descendants([iri])),
            surviving_parents=(),
            suggested_parents=tuple(suggestions.values()),
        )

    def orphaned_by_rejection(
        self, before: Mapping[str, str], after: Mapping[str, str], rejected: Iterable[CompareItem]
    ) -> set[str]:
        candidates: set[str] = set()
        for item in rejected:
            iri = item.entity.iri
            if item.change_type == "entity_added":
                candidates.update(self.children.get(iri, ()))
            elif item.change_type == "parent_added" and item.property == SUBCLASS:
                candidates.add(iri)
        return {
            iri
            for iri in candidates
            if self.available(iri, after)
            and not self.sources(iri, after)
            and self.sources(iri, before)
        }

    def needs_parent(self, marks: Mapping[str, str]) -> set[str]:
        return {
            iri
            for iri in self.items
            if self.available(iri, marks)
            and (iri in self.added or self.nodes[iri].base_parents)
            and not self.sources(iri, marks)
        }


def mark_needs_parent(items: list[CompareItem], hierarchy: CompareHierarchy) -> list[CompareItem]:
    marks = current_marks(items)
    # A missing declaration, a broken placement, or a newly added root can need a parent.
    if not any(
        item.entity.type == "class"
        and item.change_type == "entity_added"
        or (item.property == SUBCLASS and item.change_id in marks)
        or (item.change_type == "entity_removed" and item.change_id in marks)
        for item in items
    ):
        return items
    needed = ReviewParents(items, hierarchy).needs_parent(marks)
    if not needed:
        return items
    return [
        replace(item, needs_parent=True) if item.entity.iri in needed else item for item in items
    ]


@dataclass(slots=True)
class EligibleChanges:
    ids: set[str]
    needs_parent: set[str]
    missing: list[str]
    dependency_left_out: int


def eligible_changes(
    items: Sequence[CompareItem],
    hierarchy: CompareHierarchy,
    accepted: set[str],
    parents: ReviewParents,
) -> EligibleChanges:
    """Exclude incomplete dependencies, partial moves, and parentless added classes."""
    accepted = set(accepted)
    indexed = {item.change_id: item for item in items}
    dependents: dict[str, list[str]] = defaultdict(list)
    for change_id in accepted:
        for dependency in indexed[change_id].depends_on_ids:
            dependents[dependency].append(change_id)
    for move in hierarchy.moves.values():
        first, *rest = move.change_ids
        for peer in rest:
            if first in accepted:
                dependents[peer].append(first)
            if peer in accepted:
                dependents[first].append(peer)
    missing = sorted(dependents.keys() - accepted)
    missing_items = deque(missing)
    dropped: set[str] = set()
    parent_checks = deque(
        iri for iri, declaration in parents.added.items() if declaration in accepted
    )
    marks = dict.fromkeys(accepted, "accepted")
    orphaned: set[str] = set()

    while missing_items or parent_checks:
        while missing_items:
            for change_id in dependents[missing_items.popleft()]:
                if change_id in accepted:
                    accepted.remove(change_id)
                    marks.pop(change_id)
                    dropped.add(change_id)
                    missing_items.append(change_id)
                    item = indexed[change_id]
                    if item.property == SUBCLASS and item.change_type == "parent_added":
                        parent_checks.append(item.entity.iri)
                    elif item.change_type == "entity_added":
                        parent_checks.extend(parents.children.get(item.entity.iri, ()))
        if parent_checks:
            iri = parent_checks.popleft()
            declaration = parents.added.get(iri)
            if declaration in accepted and not parents.sources(iri, marks, accepted_only=True):
                assert declaration is not None
                accepted.remove(declaration)
                marks.pop(declaration)
                orphaned.add(iri)
                missing_items.append(declaration)
                parent_checks.extend(parents.children.get(iri, ()))
    return EligibleChanges(accepted, orphaned, missing, len(dropped))
