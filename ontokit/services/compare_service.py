"""Entity-level comparison between two versions of a project's ontology.

The service turns the statement difference between a base and a head graph
into review items: one item per changed statement, typed by what the change
means to a curator (a new label, a moved parent, a new entity), and keyed by a
``change_id`` that stays the same for the same base and head.

Blank nodes carry no identity across parses, so a plain set difference would
report every restriction and list as changed. Each blank node is replaced by a
canonical rendering of everything reachable from it; two graphs that hold the
same anonymous structure then produce the same statement.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import threading
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from itertools import chain
from typing import Literal as TypingLiteral
from typing import NamedTuple

from rdflib import BNode, Graph, URIRef
from rdflib import Literal as RDFLiteral
from rdflib.namespace import OWL, RDF, RDFS, SKOS
from rdflib.term import Node

ChangeType = TypingLiteral[
    "entity_added",
    "entity_removed",
    "label_added",
    "label_changed",
    "label_removed",
    "definition_added",
    "definition_changed",
    "definition_removed",
    "annotation_added",
    "annotation_changed",
    "annotation_removed",
    "parent_added",
    "parent_removed",
    "edge_added",
    "edge_removed",
    "axiom_added",
    "axiom_removed",
]
ValueKind = TypingLiteral["literal", "iri", "blank"]

# Declaration types, strongest first, so a punned entity keeps its OWL kind.
ENTITY_TYPES: tuple[tuple[URIRef, str], ...] = (
    (OWL.Class, "class"),
    (RDFS.Class, "class"),
    (OWL.ObjectProperty, "object_property"),
    (OWL.DatatypeProperty, "datatype_property"),
    (OWL.AnnotationProperty, "annotation_property"),
    (RDF.Property, "property"),
    (OWL.NamedIndividual, "individual"),
)
_ENTITY_TYPE_BY_IRI = {str(iri): name for iri, name in ENTITY_TYPES}
_ENTITY_TYPE_RANK = {str(iri): rank for rank, (iri, _) in enumerate(ENTITY_TYPES)}

LABEL_PREDICATES = frozenset(
    {
        str(RDFS.label),
        str(SKOS.prefLabel),
        str(SKOS.altLabel),
        "http://purl.org/dc/terms/title",
        "http://purl.org/dc/elements/1.1/title",
    }
)
DEFINITION_PREDICATES = frozenset(
    {str(SKOS.definition), "http://purl.obolibrary.org/obo/IAO_0000115"}
)
PARENT_PREDICATES = frozenset({str(RDFS.subClassOf), str(RDFS.subPropertyOf)})
_RDF_TYPE = str(RDF.type)

# Display order inside one entity group.
CHANGE_TYPE_ORDER: dict[str, int] = {
    name: rank
    for rank, name in enumerate(
        (
            "entity_added",
            "entity_removed",
            "label_added",
            "label_changed",
            "label_removed",
            "definition_added",
            "definition_changed",
            "definition_removed",
            "parent_added",
            "parent_removed",
            "annotation_added",
            "annotation_changed",
            "annotation_removed",
            "edge_added",
            "edge_removed",
            "axiom_added",
            "axiom_removed",
        )
    )
}

# RDF lists render iteratively, so list length does not count as nesting depth.
_MAX_BLANK_DEPTH = 200
_MAX_BLANK_RENDER_BYTES = 1024 * 1024
_MAX_GRAPH_BLANK_RENDER_BYTES = 64 * 1024 * 1024
# Prefix for axioms whose root blank node no named entity references.
AXIOM_IRI_PREFIX = "urn:ontokit:axiom:"


class CompareTooLarge(ValueError):
    """The difference exceeds the server's cap for one comparison."""


class InvalidCompareCursor(ValueError):
    """The cursor is malformed or belongs to another query."""


class StaleCompareCursor(ValueError):
    """The cursor was issued for refs that have since moved."""


class _Value(NamedTuple):
    kind: ValueKind
    value: str
    language: str | None
    datatype: str | None


StatementSlot = tuple[str, str, str, str | None, str | None]


class _Statement(NamedTuple):
    subject: str
    predicate: str
    obj: _Value

    def slot(self) -> StatementSlot:
        return self.subject, self.predicate, self.obj.kind, self.obj.language, self.obj.datatype


@dataclass(frozen=True, slots=True)
class ChangeValue:
    kind: ValueKind
    value: str
    language: str | None = None
    datatype: str | None = None


@dataclass(frozen=True, slots=True)
class CompareEntity:
    iri: str
    type: str | None
    label: str


@dataclass(frozen=True, slots=True)
class DecisionMark:
    """A reviewer's mark on one change, as stored for a base and head pair."""

    decision: str
    edited_value: ChangeValue | None = None
    comment: str | None = None
    user_id: str | None = None
    updated_at: str | None = None
    # True when the mark was made against a different base or head commit.
    stale: bool = False


UNDECIDED = "undecided"


@dataclass(slots=True)
class CompareItem:
    change_id: str
    entity: CompareEntity
    change_type: str
    property: str
    language: str | None
    before: ChangeValue | None
    after: ChangeValue | None
    origin: str = "human"
    batch_id: str | None = None
    depends_on: str | None = None
    depends_on_ids: tuple[str, ...] = ()
    decision: DecisionMark | None = None


@dataclass(slots=True)
class CompareResult:
    """Every change between two graphs, sorted for display."""

    items: list[CompareItem]
    added_entities: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    multi_valued_slots: set[StatementSlot] = field(default_factory=set)
    translation_digests: dict[str, str] = field(default_factory=dict)
    ledger_revision: int | None = None
    page_summary: CompareSummary | None = None


@dataclass(slots=True)
class CompareFilters:
    change_type: Sequence[str] = ()
    language: Sequence[str] = ()
    origin: Sequence[str] = ()
    entity_type: Sequence[str] = ()
    decision: Sequence[str] = ()

    def matches(self, item: CompareItem) -> bool:
        if self.decision:
            current = item.decision.decision if item.decision else UNDECIDED
            if current not in self.decision:
                return False
        if self.change_type and item.change_type not in self.change_type:
            return False
        if self.language and item.language not in self.language:
            return False
        if self.origin and item.origin not in self.origin:
            return False
        return not (self.entity_type and item.entity.type not in self.entity_type)

    def fingerprint(self) -> str:
        parts = [sorted(self.change_type), sorted(self.language)]
        parts += [sorted(self.origin), sorted(self.entity_type), sorted(self.decision)]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:16]


@dataclass(slots=True)
class CompareSummary:
    by_change_type: dict[str, int]
    by_language: dict[str, int]
    by_origin: dict[str, int]
    entities_changed: int
    total_changes: int
    by_decision: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class ComparePage:
    items: list[CompareItem]
    total: int
    summary: CompareSummary
    next_cursor: str | None


# --- canonical statements -------------------------------------------------


class _Canonicalizer:
    """Render each blank node as text that depends only on its content."""

    def __init__(self, graph: Graph) -> None:
        self._graph = graph
        self._memo: dict[BNode, str] = {}
        self.visited: set[BNode] = set()
        self._rendered_bytes = 0

    def _render(self, parts: Iterable[str], separator: str, *, ordered: bool) -> str:
        size = 2
        pieces: list[str] = []
        for part in parts:
            part_bytes = len(part.encode()) + (len(separator) if pieces else 0)
            size += part_bytes
            self._rendered_bytes += part_bytes
            if (
                size > _MAX_BLANK_RENDER_BYTES
                or self._rendered_bytes > _MAX_GRAPH_BLANK_RENDER_BYTES
            ):
                raise CompareTooLarge("The comparison exceeds the blank-node rendering limit")
            pieces.append(part)
        if not ordered:
            pieces.sort()
        return separator.join(pieces)

    def blank(self, node: BNode, path: frozenset[BNode] = frozenset()) -> str:
        cached = self._memo.get(node)
        if cached is not None:
            return cached
        if node in path:
            raise ValueError("Cannot compare cyclic blank-node structures")
        if len(path) >= _MAX_BLANK_DEPTH:
            raise CompareTooLarge("A blank-node structure exceeds the compare depth limit")
        self.visited.add(node)
        inner = path | {node}
        members = self._list_members(node)
        if members is not None:
            parts = (self.term(member, inner) for member in members)
            text = "(" + self._render(parts, " ", ordered=True) + ")"
            if not path:
                self._memo[node] = text
            return text
        parts = (f"<{p}> {self.term(o, inner)}" for p, o in self._graph.predicate_objects(node))
        text = "[" + self._render(parts, " ; ", ordered=False) + "]"
        if not path:
            self._memo[node] = text
        return text

    def _list_members(self, node: BNode) -> list[Node] | None:
        """Return the members of a well-formed RDF list, or None."""
        members: list[Node] = []
        seen: set[BNode] = set()
        current: Node = node
        while current != RDF.nil:
            if not isinstance(current, BNode) or current in seen:
                return None
            seen.add(current)
            pairs = list(self._graph.predicate_objects(current))
            firsts = [o for p, o in pairs if p == RDF.first]
            rests = [o for p, o in pairs if p == RDF.rest]
            if len(pairs) != 2 or len(firsts) != 1 or len(rests) != 1:
                return None
            members.append(firsts[0])
            current = rests[0]
        self.visited.update(seen)
        return members

    def term(self, node: Node, path: frozenset[BNode] = frozenset()) -> str:
        if isinstance(node, BNode):
            return self.blank(node, path)
        if len(str(node)) > _MAX_BLANK_RENDER_BYTES:
            raise CompareTooLarge("The comparison exceeds the blank-node rendering limit")
        if isinstance(node, RDFLiteral):
            if node.language:
                node = RDFLiteral(str(node), lang=node.language.lower(), normalize=False)
            return node.n3()
        return f"<{node}>"

    def value(self, node: Node) -> _Value:
        if isinstance(node, RDFLiteral):
            language = node.language.lower() if node.language else None
            datatype = str(node.datatype) if node.datatype else None
            return _Value("literal", str(node), language, datatype)
        if isinstance(node, BNode):
            return _Value("blank", self.blank(node), None, None)
        return _Value("iri", str(node), None, None)


# A blank node inside an unrooted component, or the rendered key of any other object.
_ComponentObject = BNode | str
_Component = list[tuple[BNode, str, _ComponentObject]]
# Bounds on exact matching of unrooted components; past them, compare refuses.
_MAX_UNROOTED_NODES = 500
_MAX_PINNED_CANDIDATES = 4


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def _unrooted_components(
    graph: Graph, canon: _Canonicalizer, orphans: set[BNode]
) -> list[_Component]:
    """Split blank nodes no named statement reaches into connected components.

    Each triple keeps its subject, its predicate, and either an in-component
    blank node or a rendered key for any other object, so two components can
    be matched exactly.
    """
    nodes = set(orphans)
    for node in orphans:
        nodes.update(
            o for o in graph.objects(node) if isinstance(o, BNode) and o not in canon.visited
        )
    neighbours: dict[BNode, set[BNode]] = {node: set() for node in nodes}
    triples: dict[BNode, list[tuple[BNode, str, _ComponentObject]]] = defaultdict(list)
    for node in orphans:
        for predicate, obj in graph.predicate_objects(node):
            key: _ComponentObject
            if isinstance(obj, BNode) and obj in nodes:
                key = obj
                neighbours[node].add(obj)
                neighbours[obj].add(node)
            elif isinstance(obj, BNode):
                key = "[" + canon.blank(obj)
            else:
                key = obj.n3()
            triples[node].append((node, str(predicate), key))
    components: list[_Component] = []
    seen: set[BNode] = set()
    for start in nodes:
        if start in seen:
            continue
        seen.add(start)
        pending, members = [start], []
        while pending:
            current = pending.pop()
            members.append(current)
            for other in neighbours[current] - seen:
                seen.add(other)
                pending.append(other)
        if len(members) > _MAX_UNROOTED_NODES:
            raise ValueError("An unrooted cyclic blank-node component is too large to compare")
        components.append([t for member in members for t in triples[member]])
    return components


def _component_nodes(component: _Component) -> set[BNode]:
    nodes = {s for s, _, _ in component}
    nodes.update(o for _, _, o in component if isinstance(o, BNode))
    return nodes


def _refine(component: _Component, color: dict[BNode, str]) -> dict[BNode, str]:
    """Refine node colors by neighbour colors until the partition stops splitting."""
    outgoing: dict[BNode, list[tuple[str, _ComponentObject]]] = defaultdict(list)
    incoming: dict[BNode, list[tuple[str, BNode]]] = defaultdict(list)
    for s, p, o in component:
        outgoing[s].append((p, o))
        if isinstance(o, BNode):
            incoming[o].append((p, s))
    classes = len(set(color.values()))
    while True:
        color = {
            node: _digest(
                current,
                *sorted(
                    f">{p} {color[o] if isinstance(o, BNode) else o}" for p, o in outgoing[node]
                ),
                *sorted(f"<{p} {color[s]}" for p, s in incoming[node]),
            )
            for node, current in color.items()
        }
        refined = len(set(color.values()))
        if refined == classes:
            return color
        classes = refined


def _component_colors(component: _Component) -> dict[BNode, str]:
    return _refine(component, dict.fromkeys(_component_nodes(component), ""))


def _component_key(colors: dict[BNode, str]) -> str:
    return _digest(*sorted(colors.values()))


def _same_component(
    base: _Component,
    base_colors: dict[BNode, str],
    head: _Component,
    head_colors: dict[BNode, str],
) -> bool:
    """Prove two components isomorphic with an explicit, verified node mapping.

    Stable color refinement fixes most nodes. One remaining symmetric node in
    the base is pinned against each candidate in the head; the mapping must
    then be complete and carry every triple. Otherwise the answer is no, so a
    caller refuses rather than guesses.
    """

    def verified(old: dict[BNode, str], new: dict[BNode, str]) -> bool:
        by_color = {color: node for node, color in new.items()}
        if len(by_color) != len(new) or len(set(old.values())) != len(old):
            return False
        if set(by_color) != set(old.values()):
            return False
        mapping = {node: by_color[color] for node, color in old.items()}
        moved = {(mapping[s], p, mapping[o] if isinstance(o, BNode) else o) for s, p, o in base}
        return len(base) == len(head) and moved == set(head)

    if verified(base_colors, head_colors):
        return True
    groups: dict[str, list[BNode]] = defaultdict(list)
    for node, color in base_colors.items():
        groups[color].append(node)
    symmetric = [nodes for nodes in groups.values() if len(nodes) > 1]
    if not symmetric:
        return False
    pinned = min(symmetric, key=len)[0]
    target = base_colors[pinned]
    old = _refine(base, {**base_colors, pinned: _digest(target, "!")})
    candidates = [node for node, color in head_colors.items() if color == target]
    for candidate in candidates[:_MAX_PINNED_CANDIDATES]:
        new = _refine(head, {**head_colors, candidate: _digest(target, "!")})
        if verified(old, new):
            return True
    return False


def _same_unrooted(base: list[_Component], head: list[_Component]) -> bool:
    """Return whether two graphs' unrooted components match one to one."""
    if len(base) != len(head):
        return False
    waiting: dict[str, list[tuple[_Component, dict[BNode, str]]]] = defaultdict(list)
    for component in head:
        colors = _component_colors(component)
        waiting[_component_key(colors)].append((component, colors))
    for component in base:
        colors = _component_colors(component)
        candidates = waiting.get(_component_key(colors), [])
        for index, (other, other_colors) in enumerate(candidates):
            if _same_component(component, colors, other, other_colors):
                del candidates[index]
                break
        else:
            return False
    return True


def canonical_statements(
    graph: Graph,
    *,
    blank_roots: dict[_Statement, BNode] | None = None,
    duplicates: Counter[_Statement] | None = None,
    unrooted: list[_Component] | None = None,
) -> set[_Statement]:
    """Return the graph's statements with blank nodes replaced by their content.

    Statements about a blank node fold into the named statement that refers to
    it. A blank node no statement refers to (an ``owl:AllDisjointClasses``
    axiom, for example) becomes one statement on a synthetic axiom IRI.

    Without ``duplicates`` and ``unrooted`` the function refuses structures it
    cannot represent. With them, it counts repeated blank-valued statements and
    collects unrooted cyclic components instead, so the caller can refuse only
    when those structures differ between two graphs.
    """
    canon = _Canonicalizer(graph)
    statements: set[_Statement] = set()
    referenced: set[BNode] = set()
    blank_subjects: set[BNode] = set()
    for s, p, o in graph:
        if isinstance(o, BNode):
            referenced.add(o)
        if isinstance(s, BNode):
            blank_subjects.add(s)
            continue
        value = canon.value(o)
        statement = _Statement(str(s), str(p), value)
        if value.kind == "blank" and statement in statements:
            if duplicates is None:
                raise ValueError(
                    "Cannot compare multiple indistinguishable blank nodes on one edge"
                )
            duplicates[statement] += 1
        statements.add(statement)
        if blank_roots is not None and isinstance(o, BNode):
            blank_roots[statement] = o
    for root in blank_subjects - referenced:
        text = canon.blank(root)
        axiom_iri = AXIOM_IRI_PREFIX + hashlib.sha256(text.encode()).hexdigest()[:24]
        statement = _Statement(axiom_iri, "", _Value("blank", text, None, None))
        if statement in statements:
            if duplicates is None:
                raise ValueError(
                    "Cannot compare multiple indistinguishable blank nodes at axiom roots"
                )
            duplicates[statement] += 1
        statements.add(statement)
        if blank_roots is not None:
            blank_roots[statement] = root
    orphans = blank_subjects - canon.visited
    if orphans:
        if unrooted is None:
            raise ValueError("Cannot compare an unrooted cyclic blank-node component")
        unrooted.extend(_unrooted_components(graph, canon, orphans))
    return statements


def statement_hash(
    subject: str,
    predicate: str,
    kind: str,
    value: str,
    language: str | None,
    datatype: str | None,
) -> str:
    """Hash one canonical statement; the AI proposal ledger stores the same key."""
    payload = json.dumps(
        [subject, predicate, kind, value, language.lower() if language else None, datatype],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


# --- entity facts ---------------------------------------------------------


def _declared_types(graph: Graph) -> dict[str, str]:
    declared: dict[str, tuple[int, str]] = {}
    for type_iri, name in ENTITY_TYPES:
        rank = _ENTITY_TYPE_RANK[str(type_iri)]
        for subject in graph.subjects(RDF.type, type_iri):
            if isinstance(subject, URIRef):
                key = str(subject)
                if key not in declared or rank < declared[key][0]:
                    declared[key] = (rank, name)
    return {iri: name for iri, (_, name) in declared.items()}


def _local_name(iri: str) -> str:
    tail = iri.rsplit("#", 1)[-1] if "#" in iri else iri.rstrip("/").rsplit("/", 1)[-1]
    return tail or iri


def _display_labels(graph: Graph, iris: set[str]) -> dict[str, str]:
    """Use predicate scans for large diffs and subject lookups for sparse ones."""
    if not iris:
        return {}

    best: dict[str, tuple[int, str]] = {}
    for predicate, base_rank in ((RDFS.label, 0), (SKOS.prefLabel, 3)):
        if len(iris) * 8 < len(graph):
            pairs = ((iri, obj) for iri in iris for obj in graph.objects(URIRef(iri), predicate))
        else:
            pairs = (
                (str(subject), obj)
                for subject, obj in graph.subject_objects(predicate)
                if isinstance(subject, URIRef) and str(subject) in iris
            )
        for iri, obj in pairs:
            if not isinstance(obj, RDFLiteral):
                continue
            language = (obj.language or "").lower()
            rank = base_rank + (0 if language == "en" else 1 if not language else 2)
            candidate = (rank, str(obj))
            if iri not in best or candidate < best[iri]:
                best[iri] = candidate
    return {iri: label for iri, (_, label) in best.items() if label}


# --- classification -------------------------------------------------------


def _change_id(
    iri: str,
    change_type: str,
    prop: str,
    language: str | None,
    before: _Value | None,
    after: _Value | None,
) -> str:
    payload = json.dumps(
        [iri, change_type, prop, language, before and list(before), after and list(after)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


def _kind(statement: _Statement, declared_types: dict[str, str]) -> str:
    """Name the change family a statement belongs to (without the direction)."""
    if statement.subject.startswith(AXIOM_IRI_PREFIX) and not statement.predicate:
        return "axiom"
    value = statement.obj
    if statement.predicate == _RDF_TYPE and value.kind == "iri":
        if value.value in _ENTITY_TYPE_BY_IRI and statement.subject in declared_types:
            return "declaration"
        return "edge"
    if value.kind == "literal":
        if statement.predicate in LABEL_PREDICATES:
            return "label"
        if statement.predicate in DEFINITION_PREDICATES:
            return "definition"
        return "annotation"
    if statement.predicate in PARENT_PREDICATES and value.kind == "iri":
        return "parent"
    return "edge"


def _language(statement: _Statement) -> str | None:
    return statement.obj.language if statement.obj.kind == "literal" else None


def _public(value: _Value | None) -> ChangeValue | None:
    if value is None:
        return None
    return ChangeValue(value.kind, value.value, value.language, value.datatype)


def compare_graphs(base: Graph, head: Graph, *, max_changes: int | None = None) -> CompareResult:
    """Compute every entity-level change from ``base`` to ``head``."""
    base_blank_roots: dict[_Statement, BNode] = {}
    head_blank_roots: dict[_Statement, BNode] = {}
    base_duplicates: Counter[_Statement] = Counter()
    head_duplicates: Counter[_Statement] = Counter()
    base_unrooted: list[_Component] = []
    head_unrooted: list[_Component] = []
    base_statements = canonical_statements(
        base, blank_roots=base_blank_roots, duplicates=base_duplicates, unrooted=base_unrooted
    )
    head_statements = canonical_statements(
        head, blank_roots=head_blank_roots, duplicates=head_duplicates, unrooted=head_unrooted
    )
    # Repeated or cyclic anonymous structures cannot be shown as review items.
    # Refuse only when they change, so an unchanged quirk never blocks review.
    if base_duplicates != head_duplicates:
        raise ValueError("Cannot compare a change to repeated indistinguishable blank nodes")
    if (base_unrooted or head_unrooted) and not _same_unrooted(base_unrooted, head_unrooted):
        raise ValueError("Cannot compare a change to an unrooted cyclic blank-node component")
    retained_roots = [
        (base_root, head_blank_roots[statement])
        for statement, base_root in base_blank_roots.items()
        if statement in head_blank_roots
    ]
    if retained_roots:
        _match_blank_nodes(base, head, retained_roots)
    removed = base_statements - head_statements
    added = head_statements - base_statements
    if not removed and not added and len(base) != len(head):
        raise ValueError("Cannot compare a change in blank-node sharing alone")
    if max_changes is not None and len(removed) + len(added) > max_changes:
        raise CompareTooLarge(
            f"The comparison has {len(removed) + len(added)} changed statements; "
            f"the limit is {max_changes}."
        )

    base_types = _declared_types(base)
    head_types = _declared_types(head)
    new_entities = head_types.keys() - base_types.keys()
    gone_entities = base_types.keys() - head_types.keys()
    changed_iris = {statement.subject for statement in chain(removed, added)}
    head_labels = _display_labels(head, changed_iris - gone_entities)
    base_labels = _display_labels(base, changed_iris - head_labels.keys())

    entities: dict[str, CompareEntity] = {}

    def entity(iri: str) -> CompareEntity:
        known = entities.get(iri)
        if known is not None:
            return known
        if iri.startswith(AXIOM_IRI_PREFIX):
            made = CompareEntity(iri, "axiom", "Anonymous axiom")
        else:
            label = head_labels.get(iri) or base_labels.get(iri) or _local_name(iri)
            made = CompareEntity(iri, head_types.get(iri) or base_types.get(iri), label)
        entities[iri] = made
        return made

    items: list[CompareItem] = []
    entity_change_ids: dict[str, str] = {}

    def emit(
        iri: str,
        change_type: str,
        prop: str,
        language: str | None,
        before: _Value | None,
        after: _Value | None,
    ) -> CompareItem:
        item = CompareItem(
            change_id=_change_id(iri, change_type, prop, language, before, after),
            entity=entity(iri),
            change_type=change_type,
            property=prop,
            language=language,
            before=_public(before),
            after=_public(after),
        )
        items.append(item)
        return item

    # Pair one removal with one addition of the same literal slot as a change.
    literal_slots: dict[tuple[str, str, str, str | None], dict[str, list[_Statement]]] = (
        defaultdict(lambda: {"removed": [], "added": []})
    )
    singles: list[tuple[str, str, _Statement]] = []
    for direction, statements, types in (
        ("removed", removed, base_types),
        ("added", added, head_types),
    ):
        for statement in statements:
            kind = _kind(statement, types)
            if kind in {"label", "definition", "annotation"}:
                slot = (statement.subject, kind, statement.predicate, _language(statement))
                literal_slots[slot][direction].append(statement)
            else:
                singles.append((direction, kind, statement))

    # A punned entity's lifecycle item always uses its highest-ranked declaration.
    singles.sort(
        key=lambda entry: (
            _ENTITY_TYPE_RANK.get(entry[2].obj.value, len(ENTITY_TYPES))
            if entry[1] == "declaration"
            else len(ENTITY_TYPES)
        )
    )
    for direction, kind, statement in singles:
        iri, value = statement.subject, statement.obj
        before = value if direction == "removed" else None
        after = value if direction == "added" else None
        if kind == "declaration":
            lifecycle = new_entities if direction == "added" else gone_entities
            if iri in lifecycle and iri not in entity_change_ids:
                change_type = f"entity_{direction}"
                item = emit(iri, change_type, statement.predicate, None, before, after)
                entity_change_ids[iri] = item.change_id
                continue
            kind = "edge"
        emit(iri, f"{kind}_{direction}", statement.predicate, None, before, after)

    for (iri, kind, prop, language), pair in literal_slots.items():
        gone, new = pair["removed"], pair["added"]
        if len(gone) == 1 and len(new) == 1:
            emit(iri, f"{kind}_changed", prop, language, gone[0].obj, new[0].obj)
            continue
        for statement in gone:
            emit(iri, f"{kind}_removed", prop, language, statement.obj, None)
        for statement in new:
            emit(iri, f"{kind}_added", prop, language, None, statement.obj)

    if new_entities:
        for item in items:
            references = {item.entity.iri}
            proposed = item.after
            if proposed is not None:
                references.add(item.property)
                if proposed.kind == "iri":
                    references.add(proposed.value)
                if proposed.kind == "blank":
                    root = head_blank_roots[_statement(item, proposed)]
                    for _, predicate, obj in _closure(head, root):
                        references.add(str(predicate))
                        if isinstance(obj, URIRef):
                            references.add(str(obj))

            dependencies = {entity_change_ids[iri] for iri in references & new_entities}
            dependencies.discard(item.change_id)
            item.depends_on_ids = tuple(sorted(dependencies))
            owner = entity_change_ids.get(item.entity.iri)
            if owner in dependencies:
                item.depends_on = owner

    items.sort(
        key=lambda item: (
            item.entity.label.casefold(),
            item.entity.iri,
            CHANGE_TYPE_ORDER[item.change_type],
            item.property,
            item.language or "",
            item.change_id,
        )
    )

    added_entities = {
        iri: {
            "labels": sorted(str(o) for o in head.objects(URIRef(iri), RDFS.label)),
            "definitions": sorted(str(o) for o in head.objects(URIRef(iri), SKOS.definition)),
        }
        for iri in sorted(new_entities)
    }
    changed_slots = {statement.slot(): 0 for statement in added}
    if changed_slots:
        for statement in head_statements:
            typed_slot = statement.slot()
            if typed_slot in changed_slots:
                changed_slots[typed_slot] += 1
    return CompareResult(
        items=items,
        added_entities=added_entities,
        multi_valued_slots={slot for slot, count in changed_slots.items() if count > 1},
    )


# --- origin ---------------------------------------------------------------


def apply_origins(
    items: Sequence[CompareItem], resolved: dict[str, dict[str, str | None]]
) -> list[CompareItem]:
    """Return items tagged with the ledger's origin and batch for AI-proposed entities.

    ``resolved`` maps entity IRIs to ``{"origin", "batch_id"}`` as returned by
    ``AIOriginService.resolve``. Only items that create an entity or depend on
    its creation carry the entity's origin; everything else stays ``human``.
    Items are copied when tagged, so cached results are never mutated.
    """
    tagged: list[CompareItem] = []
    for item in items:
        match = resolved.get(item.entity.iri)
        creates = item.change_type == "entity_added" or item.depends_on is not None
        if match is None or not creates:
            tagged.append(item)
            continue
        origin = match.get("origin") or "human"
        tagged.append(replace(item, origin=origin, batch_id=match.get("batch_id")))
    return tagged


# --- paging ---------------------------------------------------------------


def summarize(items: Sequence[CompareItem]) -> CompareSummary:
    by_type = Counter(item.change_type for item in items)
    by_language = Counter(item.language for item in items if item.language)
    by_origin = Counter(item.origin for item in items)
    by_decision = Counter(item.decision.decision if item.decision else UNDECIDED for item in items)
    return CompareSummary(
        by_change_type=dict(sorted(by_type.items())),
        by_language=dict(sorted(by_language.items())),
        by_origin=dict(sorted(by_origin.items())),
        entities_changed=len({item.entity.iri for item in items}),
        total_changes=len(items),
        by_decision=dict(sorted(by_decision.items())),
    )


def _encode_cursor(
    offset: int, base_sha: str, head_sha: str, filters: CompareFilters, membership: str | None
) -> str:
    raw = json.dumps(
        {"o": offset, "b": base_sha, "h": head_sha, "f": filters.fingerprint(), "m": membership}
    )
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(
    cursor: str, base_sha: str, head_sha: str, filters: CompareFilters, membership: str | None
) -> int:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()))
        offset = data["o"]
        cursor_base, cursor_head, fingerprint = data["b"], data["h"], data["f"]
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise InvalidCompareCursor("The cursor is not valid.") from exc
    if type(offset) is not int or offset < 0:
        raise InvalidCompareCursor("The cursor is not valid.")
    if fingerprint != filters.fingerprint():
        raise InvalidCompareCursor("The cursor belongs to different filters.")
    if (cursor_base, cursor_head) != (base_sha, head_sha):
        raise StaleCompareCursor(
            "The compared refs moved since the first page; restart from the first page."
        )
    if data.get("m") != membership:
        raise StaleCompareCursor(
            "The matching changes shifted since the first page; restart from the first page."
        )
    return offset


def page_items(
    items: Sequence[CompareItem],
    *,
    base_sha: str,
    head_sha: str,
    filters: CompareFilters,
    limit: int,
    cursor: str | None,
    summary: CompareSummary | None = None,
) -> ComparePage:
    """Filter and page items; the summary always covers the whole comparison."""
    matching = (
        [item for item in items if filters.matches(item)]
        if any(
            (
                filters.change_type,
                filters.language,
                filters.origin,
                filters.entity_type,
                filters.decision,
            )
        )
        else items
    )
    membership = None
    if filters.origin or filters.decision:
        membership = hashlib.sha256(
            "".join(item.change_id for item in matching).encode()
        ).hexdigest()
    offset = _decode_cursor(cursor, base_sha, head_sha, filters, membership) if cursor else 0
    page = matching[offset : offset + limit]
    end = offset + len(page)
    next_cursor = (
        _encode_cursor(end, base_sha, head_sha, filters, membership)
        if end < len(matching)
        else None
    )
    return ComparePage(
        items=list(page),
        total=len(matching),
        summary=summary or summarize(items),
        next_cursor=next_cursor,
    )


# --- cache ----------------------------------------------------------------


def _retained_bytes(result: CompareResult) -> int:
    # Estimate PY object overhead and allow four bytes per character. Repeated
    # labels and IRIs are charged for each item, even when Python shares them.
    weight = 256 + len(result.translation_digests) * 256 + len(result.multi_valued_slots) * 256
    for item in result.items:
        text_length = (
            len(item.change_id)
            + len(item.entity.iri)
            + len(item.entity.label)
            + len(item.property)
            + len(item.language or "")
            + len(item.batch_id or "")
        )
        for value in (item.before, item.after):
            if value is not None:
                text_length += (
                    len(value.value) + len(value.datatype or "") + len(value.language or "")
                )
        weight += 512 + 4 * text_length
    for iri, facts in result.added_entities.items():
        weight += 256 + 4 * (len(iri) + sum(len(v) for values in facts.values() for v in values))
    if result.page_summary is not None:
        for counts in (
            result.page_summary.by_change_type,
            result.page_summary.by_language,
            result.page_summary.by_origin,
            result.page_summary.by_decision,
        ):
            weight += 256 + sum(128 + 4 * len(key) for key in counts)
    return weight


class CompareCache:
    """An in-process LRU of immutable comparisons, bounded by count and estimated size."""

    def __init__(self, capacity: int = 8, *, max_bytes: int = 128 * 1024 * 1024) -> None:
        self._capacity = capacity
        self._max_bytes = max_bytes
        self._used_bytes = 0
        self._entries: OrderedDict[tuple[str, ...], tuple[CompareResult, int]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple[str, ...]) -> CompareResult | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries.move_to_end(key)
            return entry[0]

    def put(self, key: tuple[str, ...], result: CompareResult) -> None:
        weight = _retained_bytes(result)
        with self._lock:
            previous = self._entries.pop(key, None)
            if previous is not None:
                self._used_bytes -= previous[1]
            if weight > self._max_bytes:
                return
            self._entries[key] = result, weight
            self._used_bytes += weight
            while len(self._entries) > self._capacity or self._used_bytes > self._max_bytes:
                _, (_, removed_weight) = self._entries.popitem(last=False)
                self._used_bytes -= removed_weight

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._used_bytes = 0


compare_cache = CompareCache()


# --- apply ----------------------------------------------------------------


class ApplyError(ValueError):
    """An accepted change cannot be applied to the base graph."""


_Triple = tuple[Node, Node, Node]
# A missing predicate distinguishes a virtual axiom root from a real RDF triple.
_Carrier = tuple[Node, Node | None, Node]


def _index(graph: Graph) -> dict[_Statement, list[_Carrier]]:
    """Map each canonical statement to the triples (or axiom roots) that carry it."""
    canon = _Canonicalizer(graph)
    index: dict[_Statement, list[_Carrier]] = defaultdict(list)
    referenced: set[BNode] = set()
    blank_subjects: set[BNode] = set()
    for s, p, o in graph:
        if isinstance(o, BNode):
            referenced.add(o)
        if isinstance(s, BNode):
            blank_subjects.add(s)
            continue
        index[_Statement(str(s), str(p), canon.value(o))].append((s, p, o))
    for root in blank_subjects - referenced:
        text = canon.blank(root)
        axiom_iri = AXIOM_IRI_PREFIX + hashlib.sha256(text.encode()).hexdigest()[:24]
        index[_Statement(axiom_iri, "", _Value("blank", text, None, None))].append(
            (root, None, root)
        )
    return index


def _closure(graph: Graph, node: Node) -> list[_Triple]:
    """Return every triple reachable from ``node`` through blank nodes."""
    found: list[_Triple] = []
    pending = [node]
    seen: set[Node] = set()
    while pending:
        current = pending.pop()
        if not isinstance(current, BNode) or current in seen:
            continue
        seen.add(current)
        for p, o in graph.predicate_objects(current):
            found.append((current, p, o))
            pending.append(o)
    return found


def _remove(graph: Graph, carrier: _Carrier) -> None:
    s, p, o = carrier
    if p is not None:
        graph.remove((s, p, o))

    closure = _closure(graph, o)
    subjects = {subject for subject, _, _ in closure}
    # A retained edge may refer to the root or any descendant in the closure.
    retained = {
        node
        for node in subjects
        if any(source not in subjects for source in graph.subjects(None, node))
    }
    protected = {subject for node in retained for subject, _, _ in _closure(graph, node)}
    for triple in closure:
        if triple[0] not in protected:
            graph.remove(triple)


def _copy(source: Graph, target: Graph, carrier: _Carrier, fresh: dict[BNode, BNode]) -> None:
    """Copy a statement and its blank-node closure with shared node identities."""

    def mapped(node: Node) -> Node:
        if isinstance(node, BNode):
            return fresh.setdefault(node, BNode())
        return node

    s, p, o = carrier
    if p is not None:
        target.add((mapped(s), p, mapped(o)))
    for cs, cp, co in _closure(source, o):
        target.add((mapped(cs), cp, mapped(co)))


def _statement(item: CompareItem, value: ChangeValue) -> _Statement:
    return _Statement(
        item.entity.iri,
        item.property,
        _Value(value.kind, value.value, value.language, value.datatype),
    )


def rdf_literal(value: ChangeValue) -> RDFLiteral:
    datatype = URIRef(value.datatype) if value.datatype else None
    return RDFLiteral(value.value, lang=value.language, datatype=datatype, normalize=False)


def _blank_children(graph: Graph, node: BNode) -> dict[Node, list[BNode]]:
    groups: dict[Node, list[BNode]] = defaultdict(list)
    for predicate, child in graph.predicate_objects(node):
        if isinstance(child, BNode):
            groups[predicate].append(child)
    return groups


def _retained_blank_nodes(
    result: Graph,
    head: Graph,
    base_index: dict[_Statement, list[_Carrier]],
    head_index: dict[_Statement, list[_Carrier]],
) -> dict[BNode, BNode]:
    """Match unchanged anchors and their descendants before copying new references."""
    pending: list[tuple[BNode, BNode]] = []
    for statement, base_carriers in base_index.items():
        if statement.obj.kind != "blank" or len(base_carriers) != 1:
            continue
        head_carriers = head_index.get(statement)
        if head_carriers is None or len(head_carriers) != 1:
            continue
        ((s, p, old),) = base_carriers
        ((_, _, new),) = head_carriers
        if not isinstance(old, BNode) or not isinstance(new, BNode):
            continue
        retained = (s, p, old) in result if p is not None else (old, None, None) in result
        if retained:
            pending.append((old, new))

    return _match_blank_nodes(result, head, pending)


def _match_blank_nodes(
    base: Graph, head: Graph, pending: list[tuple[BNode, BNode]]
) -> dict[BNode, BNode]:
    """Find a one-to-one mapping for unchanged blank structures."""
    mapped: dict[BNode, BNode] = {}
    inverse: dict[BNode, BNode] = {}
    base_canon, head_canon = _Canonicalizer(base), _Canonicalizer(head)
    while pending:
        old, new = pending.pop()
        if mapped.get(new) == old:
            continue
        if new in mapped or old in inverse:
            raise ApplyError("Cannot apply changes with ambiguous blank-node sharing")
        mapped[new], inverse[old] = old, new
        old_groups, new_groups = _blank_children(base, old), _blank_children(head, new)
        if old_groups.keys() != new_groups.keys():
            raise ApplyError("An unchanged blank-node anchor has different descendants")
        for predicate, old_children in old_groups.items():
            new_children = new_groups[predicate]
            if len(old_children) != len(new_children):
                raise ApplyError("An unchanged blank-node anchor has different descendants")
            if len(old_children) > 1:
                # Siblings with equal renderings are interchangeable: pair them in order.
                old_by_text: dict[str, list[BNode]] = defaultdict(list)
                new_by_text: dict[str, list[BNode]] = defaultdict(list)
                for node in old_children:
                    old_by_text[base_canon.blank(node)].append(node)
                for node in new_children:
                    new_by_text[head_canon.blank(node)].append(node)
                if {t: len(n) for t, n in old_by_text.items()} != {
                    t: len(n) for t, n in new_by_text.items()
                }:
                    raise ApplyError("An unchanged blank-node anchor has different descendants")
                for text, olds in old_by_text.items():
                    pending.extend(zip(olds, new_by_text[text], strict=True))
            else:
                pending.append((old_children[0], new_children[0]))
    return mapped


def apply_accepted(base: Graph, head: Graph, accepted: Sequence[CompareItem]) -> Graph:
    """Return a copy of ``base`` with exactly the accepted changes applied.

    Removals run first, then additions. An addition copies its statement from
    ``head`` (blank-node structures included, with fresh blank nodes), unless
    the reviewer edited the value, which replaces the proposed literal. Entity
    removal applies to the declaration selected by that change.
    """
    result = Graph()
    for prefix, namespace in base.namespaces():
        result.bind(prefix, namespace, override=True)
    for triple in base:
        result.add(triple)
    base_index = _index(base)
    head_index = _index(head)

    for item in accepted:
        if item.before is not None:
            for carrier in base_index.get(_statement(item, item.before), []):
                _remove(result, carrier)

    has_blanks = any(item.after and item.after.kind == "blank" for item in accepted)
    fresh = _retained_blank_nodes(result, head, base_index, head_index) if has_blanks else {}
    # Repeated identical structures have no unique match in the base, so a new
    # reference into one cannot be pointed at the right retained copy.
    repeated = (
        {
            subject
            for carriers in head_index.values()
            if len(carriers) > 1
            for carrier in carriers
            for subject, _, _ in _closure(head, carrier[2])
        }
        if has_blanks
        else set()
    )
    for item in accepted:
        edited = item.decision.edited_value if item.decision else None
        if edited is not None:
            subject, predicate = URIRef(item.entity.iri), URIRef(item.property)
            result.add((subject, predicate, rdf_literal(edited)))
            continue
        if item.after is None:
            continue
        carriers = head_index.get(_statement(item, item.after))
        if not carriers:
            raise ApplyError(f"Change {item.change_id} is not in the head graph")
        if repeated and len(carriers) == 1:
            reached = {subject for subject, _, _ in _closure(head, carriers[0][2])}
            if reached & repeated:
                raise ApplyError(
                    f"Change {item.change_id} refers to a blank-node structure "
                    "that the base holds more than once, so it cannot be applied"
                )
        _copy(head, result, carriers[0], fresh)
    return result
