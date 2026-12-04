"""Pruned review levels and navigation over a comparison's effective hierarchy."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import OrderedDict, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from functools import cached_property
from threading import Lock
from typing import Literal

from ontokit.schemas.compare import (
    CompareTreeCounts,
    CompareTreeNode,
    CompareUnplacedCounts,
    ReviewDirection,
    ReviewNodeStatus,
)
from ontokit.services.compare_service import (
    CompareFilters,
    CompareHierarchy,
    CompareItem,
    HierarchyKind,
    is_undecided,
)

# (IRI, is ghost). The same IRI can be both a real row and a terminal move ghost.
_Placement = tuple[str, bool]
_DecisionBucket = Literal["undecided", "accepted", "rejected"]


def _decision_bucket(item: CompareItem) -> _DecisionBucket | None:
    if is_undecided(item):
        return "undecided"
    mark = item.decision
    if mark is not None and mark.state == "current":
        if mark.decision == "accepted":
            return "accepted"
        if mark.decision == "rejected":
            return "rejected"
    return None


@dataclass(slots=True)
class _Counts:
    matching: int = 0
    undecided: int = 0
    accepted: int = 0
    rejected: int = 0
    ai: int = 0
    needs_parent: int = 0

    def record(self, decision: _DecisionBucket | None, ai: bool) -> None:
        self.matching += 1
        self.undecided += decision == "undecided"
        self.accepted += decision == "accepted"
        self.rejected += decision == "rejected"
        self.ai += ai

    def update(self, other: _Counts) -> None:
        self.matching += other.matching
        self.undecided += other.undecided
        self.accepted += other.accepted
        self.rejected += other.rejected
        self.ai += other.ai
        self.needs_parent += other.needs_parent


_ZERO_COUNTS = _Counts()


class ReviewHierarchy:
    def __init__(
        self,
        hierarchy: CompareHierarchy,
        kind: HierarchyKind,
        filters: CompareFilters | None = None,
    ) -> None:
        self.kind: HierarchyKind = kind
        self.index = hierarchy
        self.nodes = {
            iri: node for (node_kind, iri), node in hierarchy.nodes.items() if node_kind == kind
        }
        scope = filters.subtree_scope() if filters is not None else None
        self._scope = (
            None if scope is None else {iri for node_kind, iri in scope if node_kind == kind}
        )
        self._context: set[str] = set()
        if filters is not None and self._scope and filters.subtree is not None:
            pending = [filters.subtree]
            while pending:
                iri = pending.pop()
                if iri not in self._context:
                    self._context.add(iri)
                    pending.extend(self.nodes[iri].parents)
        self.moves = {
            iri: move for (node_kind, iri), move in hierarchy.moves.items() if node_kind == kind
        }
        ghosts: dict[str, list[str]] = defaultdict(list)
        for iri, move in self.moves.items():
            for parent in move.old_parents:
                if self.in_scope(parent):
                    ghosts[parent].append(iri)
        self.ghosts = ghosts

    def sort_key(self, iri: str) -> tuple[str, str]:
        return self.nodes[iri].entity.label.casefold(), iri

    def in_scope(self, iri: str) -> bool:
        return self._scope is None or iri in self._scope

    def _allows_edge(self, parent: str, child: str) -> bool:
        return (
            self._scope is None
            or parent in self._scope
            or (parent in self._context and child in self._context)
        )

    def children(self, iri: str) -> tuple[str, ...]:
        children = self.index.children.get((self.kind, iri), ())
        if self._scope is None or iri in self._scope:
            return children
        return tuple(child for child in children if self._allows_edge(iri, child))

    def parents(self, iri: str) -> Iterator[str]:
        return (parent for parent in self.nodes[iri].parents if self._allows_edge(parent, iri))

    @cached_property
    def roots(self) -> list[str]:
        visible = self.nodes.keys() if self._scope is None else self._scope | self._context
        roots = [iri for iri in visible if not self.nodes[iri].parents]
        seen: set[str] = set()

        def visit(start: str) -> None:
            pending = [start]
            while pending:
                iri = pending.pop()
                if iri not in seen:
                    seen.add(iri)
                    pending.extend(self.children(iri))

        for root in roots:
            visit(root)
        # A cycle without any natural root still needs an entry point.
        for iri in sorted(visible - seen, key=self.sort_key):
            if iri not in seen:
                roots.append(iri)
                visit(iri)
        return sorted(roots, key=self.sort_key)

    def rows(self, parent: str | None) -> list[_Placement]:
        if parent is None:
            return [(iri, False) for iri in self.roots]
        rows = [(iri, False) for iri in self.children(parent)]
        rows.extend((iri, True) for iri in self.ghosts.get(parent, ()))
        return sorted(rows, key=lambda row: (*self.sort_key(row[0]), row[1]))

    def locate(self, iri: str) -> list[list[str]]:
        if iri not in self.nodes:
            return []
        roots = set(self.roots)

        def parents(entity: str) -> Iterator[str]:
            node = self.nodes[entity]
            yield from sorted(node.parents, key=self.sort_key)
            if node.head_parents is not None:
                yield from sorted(
                    set(node.base_parents or ()) - set(node.head_parents), key=self.sort_key
                )

        paths: list[list[str]] = []
        path = [iri]
        visited = {iri}
        stack = [parents(iri)]
        if iri in roots:
            paths.append(path[:])
        while stack and len(paths) < 10:
            parent = next(stack[-1], None)
            if parent is None:
                stack.pop()
                visited.remove(path.pop())
                continue
            if parent in visited:
                continue
            path.append(parent)
            visited.add(parent)
            stack.append(parents(parent))
            if parent in roots:
                paths.append(path[::-1])
        return paths


@dataclass(slots=True)
class _ReviewOrder:
    changes: list[tuple[CompareItem, bool]]
    positions: dict[str, int]
    parents: dict[str, str | None]
    ghost_parents: dict[str, str | None]
    matching_positions: list[int]

    def path(self, iri: str, ghost: bool) -> list[str]:
        path = [iri]
        parent = (self.ghost_parents if ghost else self.parents)[iri]
        while parent is not None:
            path.append(parent)
            parent = self.parents[parent]
        return path[::-1]


class ReviewTree:
    def __init__(
        self,
        hierarchy: CompareHierarchy,
        items: Sequence[CompareItem],
        kind: HierarchyKind,
        filters: CompareFilters,
    ) -> None:
        self.structure = ReviewHierarchy(hierarchy, kind, filters)
        self._items: dict[_Placement, list[CompareItem]] = defaultdict(list)
        self._own_counts: dict[str, _Counts] = defaultdict(_Counts)
        self._matching_ids: set[str] = set()
        self._totals: dict[str, _Counts] = {}
        # Keep Next's old path where it exists in scope. A head-only scope
        # navigates the same changes through the moved row.
        move_placements = {
            iri: (iri, any(self.structure.in_scope(parent) for parent in move.old_parents))
            for iri, move in self.structure.moves.items()
        }
        matching_moves: dict[str, bool] = {}
        needs_parent: set[str] = set()
        unplaced = undecided_unplaced = 0

        for item in items:
            iri = item.entity.iri
            node = self.structure.nodes.get(iri)
            move_kind = hierarchy.move_changes.get(item.change_id)
            matches = filters.matches(item)
            if node is not None and (
                move_kind == kind
                or (move_kind is None and item.entity.type in (None, node.entity.type))
            ):
                key = (iri, False) if move_kind is None else move_placements[iri]
                self._items[key].append(item)
                if matches:
                    self._matching_ids.add(item.change_id)
                    if kind == "class" and item.needs_parent:
                        needs_parent.add(iri)
                    ai = item.origin in ("ai", "ai_edited")
                    if move_kind is None:
                        self._own_counts[iri].record(_decision_bucket(item), ai)
                    else:
                        matching_moves[iri] = matching_moves.get(iri, False) or ai
            elif (
                matches
                and item.entity.type in (None, "axiom")
                and ("class", iri) not in hierarchy.nodes
                and ("property", iri) not in hierarchy.nodes
            ):
                unplaced += 1
                undecided_unplaced += is_undecided(item)

        self.unplaced = CompareUnplacedCounts(matching=unplaced, undecided=undecided_unplaced)
        self._matching_moves = matching_moves.keys()
        for iri, ai in matching_moves.items():
            if self.structure.in_scope(iri):
                move_ids = set(self.structure.moves[iri].change_ids)
                decisions: set[_DecisionBucket | None] = {
                    _decision_bucket(item)
                    for item in self._items[move_placements[iri]]
                    if item.change_id in move_ids
                }
                # A legacy partial mark still needs a decision on its unmarked half.
                decision: _DecisionBucket | None = "undecided" if "undecided" in decisions else None
                if len(decisions) == 1:
                    decision = decisions.pop()
                self._own_counts[iri].record(decision, ai)
        for iri in needs_parent:
            self._own_counts[iri].needs_parent = 1
        self._visible = self._matching_ancestors()

    def _matching_ancestors(self) -> set[str]:
        pending = list(self._own_counts)
        for iri in self._matching_moves:
            pending.extend(
                parent
                for parent in self.structure.moves[iri].old_parents
                if self.structure.in_scope(parent)
            )
        visible: set[str] = set()
        while pending:
            iri = pending.pop()
            if iri not in visible:
                visible.add(iri)
                pending.extend(self.structure.parents(iri))
        return visible

    def _is_visible(self, placement: _Placement) -> bool:
        iri, ghost = placement
        return iri in self._matching_moves if ghost else iri in self._visible

    def _subtree_counts(self, iri: str) -> _Counts:
        cached = self._totals.get(iri)
        if cached is not None:
            return cached
        seen: set[str] = set()
        pending = [iri]
        totals = _Counts()
        while pending:
            node = pending.pop()
            if node in seen or node not in self._visible:
                continue
            seen.add(node)
            own_counts = self._own_counts.get(node)
            if own_counts is not None:
                totals.update(own_counts)
            pending.extend(self.structure.children(node))
        self._totals[iri] = totals
        return totals

    def _status(self, iri: str, ghost: bool) -> ReviewNodeStatus:
        node = self.structure.nodes[iri]
        if ghost:
            return "moved_from"
        if node.head_parents is None:
            return "removed"
        if node.base_parents is None:
            return "added"
        if iri in self.structure.moves:
            return "moved"
        return "changed" if (iri, False) in self._items else "unchanged"

    def level(self, parent: str | None) -> list[CompareTreeNode]:
        nodes: list[CompareTreeNode] = []
        for placement in self.structure.rows(parent):
            if not self._is_visible(placement):
                continue
            iri, ghost = placement
            entity = self.structure.nodes[iri].entity
            own_counts = _ZERO_COUNTS if ghost else self._own_counts.get(iri, _ZERO_COUNTS)
            totals = _ZERO_COUNTS if ghost else self._subtree_counts(iri)
            move = self.structure.moves.get(iri)
            nodes.append(
                CompareTreeNode(
                    iri=iri,
                    label=entity.label,
                    entity_type=entity.type or self.structure.kind,
                    status=self._status(iri, ghost),
                    moved_from=list(move.old_parents) if move and not ghost else [],
                    moved_to=list(move.new_parents) if move and ghost else [],
                    has_children=not ghost
                    and (
                        any(child in self._visible for child in self.structure.children(iri))
                        or any(
                            child in self._matching_moves
                            for child in self.structure.ghosts.get(iri, ())
                        )
                    ),
                    counts=CompareTreeCounts(
                        matching=totals.matching,
                        undecided=totals.undecided,
                        accepted=totals.accepted,
                        rejected=totals.rejected,
                        ai=totals.ai,
                        self_matching=own_counts.matching,
                        self_undecided=own_counts.undecided,
                        self_accepted=own_counts.accepted,
                        self_rejected=own_counts.rejected,
                        self_ai=own_counts.ai,
                        needs_parent=totals.needs_parent,
                        self_needs_parent=own_counts.needs_parent,
                    ),
                )
            )
        return nodes

    @cached_property
    def _order(self) -> _ReviewOrder:
        # Keep unfiltered positions so deciding the selected change leaves it a valid anchor.
        order = _ReviewOrder([], {}, {}, {}, [])
        pending: list[tuple[_Placement, str | None]] = [
            (placement, None) for placement in reversed(self.structure.rows(None))
        ]
        while pending:
            placement, parent = pending.pop()
            iri, ghost = placement
            parents = order.ghost_parents if ghost else order.parents
            if iri in parents:
                continue
            parents[iri] = parent
            for item in self._items.get(placement, ()):
                position = len(order.changes)
                order.positions[item.change_id] = position
                if item.change_id in self._matching_ids:
                    order.matching_positions.append(position)
                order.changes.append((item, ghost))
            if not ghost:
                pending.extend((child, iri) for child in reversed(self.structure.rows(iri)))
        return order

    def step(
        self, after: str | None, direction: ReviewDirection
    ) -> tuple[CompareItem | None, list[str]]:
        order = self._order
        positions = order.matching_positions
        if after is None:
            index = 0 if direction == "next" else len(positions) - 1
        elif (anchor := order.positions.get(after)) is None:
            return None, []
        elif direction == "next":
            index = bisect_right(positions, anchor)
        else:
            index = bisect_left(positions, anchor) - 1
        if 0 <= index < len(positions):
            item, ghost = order.changes[positions[index]]
            return item, order.path(item.entity.iri, ghost)
        return None, []


# Only revisioned Postgres snapshots are shared across requests. Keep at most a
# few filtered indexes so cached snapshots cannot accumulate across projects.
_TREE_CACHE_LIMIT = 4
_tree_cache: OrderedDict[tuple[str, ...], ReviewTree] = OrderedDict()
_tree_cache_lock = Lock()


def review_tree(
    key: tuple[str, ...] | None,
    hierarchy: CompareHierarchy,
    items: Sequence[CompareItem],
    kind: HierarchyKind,
    filters: CompareFilters,
) -> ReviewTree:
    if key is None:
        return ReviewTree(hierarchy, items, kind, filters)
    cache_key = (*key, kind, filters.fingerprint())
    with _tree_cache_lock:
        cached = _tree_cache.get(cache_key)
        if cached is not None:
            _tree_cache.move_to_end(cache_key)
            return cached
    tree = ReviewTree(hierarchy, items, kind, filters)
    with _tree_cache_lock:
        _tree_cache[cache_key] = tree
        _tree_cache.move_to_end(cache_key)
        if len(_tree_cache) > _TREE_CACHE_LIMIT:
            _tree_cache.popitem(last=False)
    return tree
