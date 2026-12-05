"""Tests for the entity-level compare service."""

from __future__ import annotations

import time

import pytest
from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import OWL, RDF, RDFS, SKOS

from ontokit.services.compare_service import (
    AXIOM_IRI_PREFIX,
    CompareCache,
    CompareFilters,
    CompareItem,
    CompareResult,
    CompareTooLarge,
    InvalidCompareCursor,
    StaleCompareCursor,
    apply_origins,
    canonical_statements,
    compare_graphs,
    page_items,
)

EX = Namespace("http://example.org/onto#")

PREFIXES = """
@prefix : <http://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
"""

BASE = (
    PREFIXES
    + """
<http://example.org/onto> a owl:Ontology .
:Contract a owl:Class ;
    rdfs:label "Contract"@en ;
    rdfs:label "Contrat"@fr ;
    skos:definition "A binding agreement."@en ;
    rdfs:comment "Old note" ;
    rdfs:subClassOf :Document ;
    rdfs:subClassOf [ a owl:Restriction ;
        owl:onProperty :hasParty ; owl:someValuesFrom :Party ] .
:Document a owl:Class ; rdfs:label "Document"@en .
:Agreement a owl:Class ; rdfs:label "Agreement"@en .
:Party a owl:Class ; rdfs:label "Party"@en .
:Obsolete a owl:Class ; rdfs:label "Obsolete"@en ; rdfs:subClassOf :Document .
:hasParty a owl:ObjectProperty ; rdfs:label "has party"@en .
:governs a owl:ObjectProperty .
"""
)

HEAD = (
    PREFIXES
    + """
<http://example.org/onto> a owl:Ontology .
:Contract a owl:Class ;
    rdfs:label "Contract"@en ;
    rdfs:label "Contrato"@es ;
    skos:definition "A legally binding agreement."@en ;
    rdfs:comment "New note" ;
    rdfs:subClassOf :Agreement ;
    rdfs:seeAlso :Agreement ;
    rdfs:subClassOf [ a owl:Restriction ;
        owl:onProperty :hasParty ; owl:someValuesFrom :Party ] .
:Document a owl:Class ; rdfs:label "Document"@en .
:Agreement a owl:Class ; rdfs:label "Agreement"@en .
:Party a owl:Class ; rdfs:label "Party"@en .
:Lease a owl:Class ;
    rdfs:label "Lease"@en ;
    rdfs:label "Arrendamiento"@es ;
    rdfs:subClassOf :Contract .
:hasParty a owl:ObjectProperty ; rdfs:label "has party"@en .
:governs a owl:ObjectProperty .
[] a owl:AllDisjointClasses ; owl:members ( :Document :Party :Agreement ) .
"""
)


def _graph(text: str, fmt: str = "turtle") -> Graph:
    graph = Graph()
    graph.parse(data=text, format=fmt)
    return graph


def _by_type(items: list[CompareItem]) -> dict[str, list[CompareItem]]:
    grouped: dict[str, list[CompareItem]] = {}
    for item in items:
        grouped.setdefault(item.change_type, []).append(item)
    return grouped


@pytest.fixture
def result() -> CompareResult:
    return compare_graphs(_graph(BASE), _graph(HEAD))


class TestChangeTypes:
    def test_label_added_carries_language(self, result: CompareResult) -> None:
        added = [
            i
            for i in _by_type(result.items)["label_added"]
            if i.entity.iri == str(EX.Contract) and i.language == "es"
        ]
        assert len(added) == 1
        assert added[0].after is not None
        assert added[0].after.value == "Contrato"
        assert added[0].before is None
        assert added[0].property == str(RDFS.label)

    def test_label_removed(self, result: CompareResult) -> None:
        removed = _by_type(result.items)["label_removed"]
        fr = [i for i in removed if i.entity.iri == str(EX.Contract)]
        assert [(i.language, i.before and i.before.value) for i in fr] == [("fr", "Contrat")]

    def test_definition_changed_pairs_before_and_after(self, result: CompareResult) -> None:
        (changed,) = _by_type(result.items)["definition_changed"]
        assert changed.language == "en"
        assert changed.before is not None and changed.after is not None
        assert changed.before.value == "A binding agreement."
        assert changed.after.value == "A legally binding agreement."

    def test_annotation_changed(self, result: CompareResult) -> None:
        (changed,) = _by_type(result.items)["annotation_changed"]
        assert changed.property == str(RDFS.comment)
        assert changed.language is None
        assert (changed.before and changed.before.value) == "Old note"
        assert (changed.after and changed.after.value) == "New note"

    def test_parent_moves(self, result: CompareResult) -> None:
        grouped = _by_type(result.items)
        contract_added = [i for i in grouped["parent_added"] if i.entity.iri == str(EX.Contract)]
        contract_removed = [
            i for i in grouped["parent_removed"] if i.entity.iri == str(EX.Contract)
        ]
        assert [i.after and i.after.value for i in contract_added] == [str(EX.Agreement)]
        assert [i.before and i.before.value for i in contract_removed] == [str(EX.Document)]

    def test_edge_added(self, result: CompareResult) -> None:
        (edge,) = _by_type(result.items)["edge_added"]
        assert edge.property == str(RDFS.seeAlso)
        assert edge.after is not None and edge.after.kind == "iri"

    def test_entity_added_and_dependents(self, result: CompareResult) -> None:
        grouped = _by_type(result.items)
        (lease,) = [i for i in grouped["entity_added"] if i.entity.iri == str(EX.Lease)]
        assert lease.entity.type == "class"
        assert lease.entity.label == "Lease"
        dependents = [i for i in result.items if i.entity.iri == str(EX.Lease) and i is not lease]
        assert {i.change_type for i in dependents} == {"label_added", "parent_added"}
        assert all(i.depends_on == lease.change_id for i in dependents)
        assert {i.language for i in dependents if i.change_type == "label_added"} == {
            "en",
            "es",
        }
        assert set(result.added_entities) == {str(EX.Lease)}
        assert result.added_entities[str(EX.Lease)]["labels"] == ["Arrendamiento", "Lease"]

    def test_entity_removed_keeps_base_label(self, result: CompareResult) -> None:
        (gone,) = _by_type(result.items)["entity_removed"]
        assert gone.entity.iri == str(EX.Obsolete)
        assert gone.entity.label == "Obsolete"
        others = [i for i in result.items if i.entity.iri == str(EX.Obsolete) and i is not gone]
        assert {i.change_type for i in others} == {"label_removed", "parent_removed"}
        assert all(i.depends_on is None for i in others)

    def test_anonymous_axiom_added(self, result: CompareResult) -> None:
        (axiom,) = _by_type(result.items)["axiom_added"]
        assert axiom.entity.iri.startswith(AXIOM_IRI_PREFIX)
        assert axiom.entity.type == "axiom"
        assert axiom.after is not None and axiom.after.kind == "blank"
        members = axiom.after.value
        assert members.index(str(EX.Document)) < members.index(str(EX.Party))

    def test_unchanged_restriction_is_not_reported(self, result: CompareResult) -> None:
        blanks = [
            i
            for i in result.items
            if i.entity.iri == str(EX.Contract)
            and ((i.before and i.before.kind == "blank") or (i.after and i.after.kind == "blank"))
        ]
        assert blanks == []

    def test_every_change_type_family_is_covered(self, result: CompareResult) -> None:
        assert set(_by_type(result.items)) == {
            "entity_added",
            "entity_removed",
            "label_added",
            "label_removed",
            "definition_changed",
            "annotation_changed",
            "parent_added",
            "parent_removed",
            "edge_added",
            "axiom_added",
        }


class TestBlankNodesAndLiterals:
    def test_identical_graphs_in_different_syntax_have_no_changes(self) -> None:
        turtle = _graph(HEAD)
        xml = _graph(turtle.serialize(format="xml"), "xml")
        assert compare_graphs(turtle, xml).items == []

    def test_changed_restriction_reports_blank_values(self) -> None:
        head = HEAD.replace("owl:someValuesFrom :Party", "owl:allValuesFrom :Party")
        items = compare_graphs(_graph(HEAD), _graph(head)).items
        kinds = sorted(
            (i.change_type, (i.before or i.after).kind)  # type: ignore[union-attr]
            for i in items
        )
        assert kinds == [("edge_added", "blank"), ("edge_removed", "blank")]
        assert all(i.property == str(RDFS.subClassOf) for i in items)

    def test_long_lists_are_compared_in_full(self) -> None:
        def ontology(last: str) -> str:
            members = " ".join(f":M{n}" for n in range(400)) + f" :{last}"
            return PREFIXES + f":U a owl:Class ; owl:unionOf ( {members} ) .\n"

        items = compare_graphs(_graph(ontology("A")), _graph(ontology("B"))).items
        assert sorted(i.change_type for i in items) == ["edge_added", "edge_removed"]

    def test_language_tags_compare_case_insensitively(self) -> None:
        base = Graph()
        base.add((EX.A, RDFS.label, Literal("Hola", lang="es-MX")))
        head = Graph()
        head.add((EX.A, RDFS.label, Literal("Hola", lang="ES-mx")))
        assert compare_graphs(base, head).items == []

    def test_datatype_change_is_a_change(self) -> None:
        base = Graph()
        base.add((EX.A, RDFS.comment, Literal("1")))
        head = Graph()
        head.add((EX.A, RDFS.comment, Literal("1", datatype=URIRef(str(RDF) + "XMLLiteral"))))
        (item,) = compare_graphs(base, head).items
        assert item.change_type == "annotation_changed"

    def test_several_values_in_one_slot_stay_separate(self) -> None:
        base = Graph()
        base.add((EX.A, SKOS.altLabel, Literal("x", lang="en")))
        head = Graph()
        head.add((EX.A, SKOS.altLabel, Literal("y", lang="en")))
        head.add((EX.A, SKOS.altLabel, Literal("z", lang="en")))
        types = sorted(i.change_type for i in compare_graphs(base, head).items)
        assert types == ["label_added", "label_added", "label_removed"]

    def test_canonical_statements_fold_blank_subjects(self) -> None:
        statements = canonical_statements(_graph(BASE))
        assert all(not s.subject.startswith("_:") for s in statements)


class TestStability:
    def test_change_ids_are_stable_across_parses(self) -> None:
        first = compare_graphs(_graph(BASE), _graph(HEAD)).items
        head_xml = _graph(_graph(HEAD).serialize(format="xml"), "xml")
        second = compare_graphs(_graph(BASE), head_xml).items
        assert [i.change_id for i in first] == [i.change_id for i in second]
        assert len({i.change_id for i in first}) == len(first)

    def test_items_group_by_entity(self, result: CompareResult) -> None:
        seen: list[str] = []
        for item in result.items:
            if not seen or seen[-1] != item.entity.iri:
                assert item.entity.iri not in seen, "entity group split across the list"
                seen.append(item.entity.iri)


class TestOriginsAndPaging:
    def test_apply_origins_tags_creation_and_dependents_only(self, result: CompareResult) -> None:
        resolved: dict[str, dict[str, str | None]] = {
            str(EX.Lease): {"origin": "ai", "batch_id": "b-1", "model": "m"},
            str(EX.Contract): {"origin": "ai", "batch_id": "b-2", "model": "m"},
        }
        tagged = apply_origins(result.items, resolved)
        lease = [i for i in tagged if i.entity.iri == str(EX.Lease)]
        assert {(i.origin, i.batch_id) for i in lease} == {("ai", "b-1")}
        contract = [i for i in tagged if i.entity.iri == str(EX.Contract)]
        assert {i.origin for i in contract} == {"human"}
        # The cached result is never mutated.
        assert {i.origin for i in result.items} == {"human"}

    def test_filters_and_summary(self, result: CompareResult) -> None:
        filters = CompareFilters(change_type=["label_added"], language=["es"])
        page = page_items(
            result.items, base_sha="b", head_sha="h", filters=filters, limit=50, cursor=None
        )
        assert page.total == 2
        assert {i.entity.iri for i in page.items} == {str(EX.Contract), str(EX.Lease)}
        assert page.summary.total_changes == len(result.items)
        assert page.summary.by_language["es"] == 2
        assert page.summary.by_origin == {"human": len(result.items)}
        assert page.next_cursor is None

    def test_cursor_walks_every_item_once(self, result: CompareResult) -> None:
        filters = CompareFilters()
        seen: list[str] = []
        cursor = None
        while True:
            page = page_items(
                result.items, base_sha="b", head_sha="h", filters=filters, limit=3, cursor=cursor
            )
            seen += [i.change_id for i in page.items]
            cursor = page.next_cursor
            if cursor is None:
                break
        assert seen == [i.change_id for i in result.items]

    def test_cursor_rejects_moved_refs_and_other_filters(self, result: CompareResult) -> None:
        first = page_items(
            result.items, base_sha="b", head_sha="h", filters=CompareFilters(), limit=2, cursor=None
        )
        assert first.next_cursor
        with pytest.raises(StaleCompareCursor):
            page_items(
                result.items,
                base_sha="b",
                head_sha="h2",
                filters=CompareFilters(),
                limit=2,
                cursor=first.next_cursor,
            )
        with pytest.raises(InvalidCompareCursor):
            page_items(
                result.items,
                base_sha="b",
                head_sha="h",
                filters=CompareFilters(origin=["ai"]),
                limit=2,
                cursor=first.next_cursor,
            )
        with pytest.raises(InvalidCompareCursor):
            page_items(
                result.items,
                base_sha="b",
                head_sha="h",
                filters=CompareFilters(),
                limit=2,
                cursor="not-a-cursor",
            )

    def test_cache_evicts_oldest(self) -> None:
        cache = CompareCache(capacity=2)
        for key in ("a", "b", "c"):
            cache.put((key,), CompareResult(items=[]))
        assert cache.get(("a",)) is None
        assert cache.get(("c",)) is not None


class TestScale:
    def test_cap_refuses_oversized_comparisons(self) -> None:
        head = Graph()
        for n in range(20):
            head.add((EX[f"C{n}"], RDF.type, OWL.Class))
        with pytest.raises(CompareTooLarge):
            compare_graphs(Graph(), head, max_changes=10)

    def test_fifty_thousand_changes_within_budget(self) -> None:
        """A 50,000-change comparison stays inside an interactive budget.

        The draft adds Spanish labels to 20,000 existing classes, changes
        10,000 definitions, adds 10,000 seeAlso edges, and creates 5,000
        classes with a label and a parent (15,000 items): 55,000 items in all.
        Measured on a four-core cloud container (2026-12-04), the diff takes
        2.0 to 2.4 s and a filtered page about 45 ms. The bounds give a slower
        CI host about six times that room and still catch a quadratic
        regression, which at this size takes minutes.
        """
        base, head = Graph(), Graph()
        for n in range(20_000):
            cls = EX[f"C{n}"]
            for graph in (base, head):
                graph.add((cls, RDF.type, OWL.Class))
                graph.add((cls, RDFS.label, Literal(f"Class {n}", lang="en")))
            head.add((cls, RDFS.label, Literal(f"Clase {n}", lang="es")))
            if n < 10_000:
                base.add((cls, SKOS.definition, Literal(f"Old {n}", lang="en")))
                head.add((cls, SKOS.definition, Literal(f"New {n}", lang="en")))
                head.add((cls, RDFS.seeAlso, EX[f"C{n + 1}"]))
        for n in range(5_000):
            new = EX[f"N{n}"]
            head.add((new, RDF.type, OWL.Class))
            head.add((new, RDFS.label, Literal(f"New class {n}", lang="en")))
            head.add((new, RDFS.subClassOf, EX[f"C{n}"]))

        started = time.perf_counter()
        result = compare_graphs(base, head, max_changes=250_000)
        diff_seconds = time.perf_counter() - started

        assert len(result.items) == 55_000
        counts = _by_type(result.items)
        assert len(counts["label_added"]) == 25_000
        assert len(counts["definition_changed"]) == 10_000
        assert len(counts["edge_added"]) == 10_000
        assert len(counts["entity_added"]) == 5_000
        assert len(counts["parent_added"]) == 5_000
        assert diff_seconds < 15, f"diff took {diff_seconds:.2f}s"

        started = time.perf_counter()
        page = page_items(
            result.items,
            base_sha="b",
            head_sha="h",
            filters=CompareFilters(change_type=["label_added"], language=["es"]),
            limit=500,
            cursor=None,
        )
        page_seconds = time.perf_counter() - started
        assert page.total == 20_000
        assert len(page.items) == 500
        assert page_seconds < 1.0, f"page took {page_seconds:.3f}s"


def test_punned_entity_uses_class_as_primary_declaration() -> None:
    empty = _graph(PREFIXES)
    punned = _graph(PREFIXES + ":A a owl:NamedIndividual, owl:Class, owl:ObjectProperty .")
    for base, head, direction in ((empty, punned, "added"), (punned, empty, "removed")):
        (lifecycle,) = [
            item
            for item in compare_graphs(base, head).items
            if item.change_type == f"entity_{direction}"
        ]
        value = lifecycle.after or lifecycle.before
        assert value is not None and value.value == str(OWL.Class)


def test_blank_node_literals_compare_language_tags_case_insensitively() -> None:
    base = _graph(PREFIXES + ':A :p [ :name "Name"@EN ] .')
    head = _graph(PREFIXES + ':A :p [ :name "Name"@en ] .')
    assert compare_graphs(base, head).items == []


def test_unrooted_cycle_is_never_silently_omitted() -> None:
    base = _graph(PREFIXES)
    head = _graph(PREFIXES + "_:a :p _:b . _:b :p _:a .")
    with pytest.raises(ValueError, match="cyclic blank-node"):
        compare_graphs(base, head)


def test_multiple_equivalent_blank_edges_are_never_silently_collapsed() -> None:
    base = _graph(PREFIXES + ':A :p [ :name "name" ] .')
    head = _graph(PREFIXES + ':A :p [ :name "name" ], [ :name "name" ] .')
    with pytest.raises(ValueError, match="indistinguishable blank nodes"):
        compare_graphs(base, head)


def test_cache_evicts_by_retained_weight_before_entry_count() -> None:
    base = _graph(PREFIXES)
    head = _graph(PREFIXES + ':A rdfs:label "One fairly short label" .')
    result = compare_graphs(base, head)
    cache = CompareCache(capacity=8, max_bytes=1_400)
    cache.put(("first",), result)
    assert cache.get(("first",)) is result
    cache.put(("second",), result)
    assert cache.get(("first",)) is None
    assert cache.get(("second",)) is result


def test_anonymous_restriction_depends_on_new_referenced_entity() -> None:
    base = _graph(PREFIXES + ":A a owl:Class .")
    head = _graph(
        PREFIXES
        + ":A a owl:Class ; rdfs:subClassOf [ owl:someValuesFrom :New ] ."
        + " :New a owl:Class ."
    )
    items = compare_graphs(base, head).items
    declaration = next(item for item in items if item.change_type == "entity_added")
    restriction = next(item for item in items if item.change_type == "edge_added")
    assert restriction.depends_on_ids == (declaration.change_id,)


def test_changed_sharing_of_equivalent_blank_roots_is_not_omitted_from_compare() -> None:
    base = _graph(
        PREFIXES + ':A :p _:x . :B :p _:x . :C :p _:y . :D :p _:y . _:x :q "v" . _:y :q "v" .'
    )
    head = _graph(
        PREFIXES
        + ':A :p _:x . :C :p _:x . :B :p _:y . :D :p _:y . _:x :q "v" . _:y :q "v" .'
        + ':A rdfs:label "A" .'
    )
    with pytest.raises(ValueError, match="ambiguous blank-node sharing"):
        compare_graphs(base, head)


def test_oversized_blank_value_fails_with_a_resource_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from ontokit.services import compare_service

    monkeypatch.setattr(compare_service, "_MAX_BLANK_RENDER_BYTES", 32, raising=False)
    base = _graph(PREFIXES)
    head = _graph(
        PREFIXES + ':A :p [ :q "This is an ordinary but moderately sized annotation." ] .'
    )
    with pytest.raises(CompareTooLarge, match="blank-node rendering"):
        compare_graphs(base, head)


_QUIRKS = (
    ':A :p [ :name "name" ], [ :name "name" ] .\n'
    '_:a :p _:b . _:b :p _:a ; :name "loop" .\n'
    ":B :p [ :q [ :r 1 ], [ :r 1 ] ] .\n"
)


def test_unchanged_repeated_and_cyclic_blank_structures_do_not_block_review() -> None:
    base = _graph(PREFIXES + _QUIRKS)
    head = _graph(PREFIXES + _QUIRKS + ':A rdfs:label "A"@en .')
    items = compare_graphs(base, head).items
    assert [(i.change_type, i.language) for i in items] == [("label_added", "en")]


def test_a_changed_unrooted_cycle_is_still_refused() -> None:
    base = _graph(PREFIXES + '_:a :p _:b . _:b :p _:a ; :name "loop" .')
    head = _graph(PREFIXES + '_:a :p _:b . _:b :p _:a ; :name "changed" .')
    with pytest.raises(ValueError, match="unrooted cyclic"):
        compare_graphs(base, head)


def test_a_rewired_unrooted_cycle_is_refused() -> None:
    base = _graph(PREFIXES + "_:a :p _:b . _:b :q _:a .")
    head = _graph(PREFIXES + "_:a :p _:b . _:b :q _:b . _:a :q _:a .")
    with pytest.raises(ValueError, match="unrooted cyclic"):
        compare_graphs(base, head)


def _loops(*sizes: int) -> str:
    """Unrooted rings of one predicate, sized as given."""
    lines, start = [], 0
    for size in sizes:
        lines += [f"_:n{start + i} :p _:n{start + (i + 1) % size} ." for i in range(size)]
        start += size
    return "\n".join(lines)


def test_one_loop_split_into_two_with_equal_colors_is_refused() -> None:
    # Every node looks alike to color refinement in both graphs.
    base, head = _graph(PREFIXES + _loops(6)), _graph(PREFIXES + _loops(3, 3))
    with pytest.raises(ValueError, match="unrooted cyclic"):
        compare_graphs(base, head)


def test_a_symmetric_loop_rewired_into_a_same_sized_loop_is_refused() -> None:
    # One component, same size and colors, but :q now crosses the ring.
    ring = _loops(4) + "\n_:n0 :q _:n1 . _:n2 :q _:n3 ."
    crossed = _loops(4) + "\n_:n0 :q _:n1 . _:n1 :q _:n2 ."
    with pytest.raises(ValueError, match="unrooted cyclic"):
        compare_graphs(_graph(PREFIXES + ring), _graph(PREFIXES + crossed))


def test_an_unchanged_symmetric_loop_reparsed_does_not_block_review() -> None:
    base = _graph(PREFIXES + _loops(50, 50))
    head = _graph(PREFIXES + _loops(50, 50) + '\n:A rdfs:label "A"@en .')
    assert [i.change_type for i in compare_graphs(base, head).items] == ["label_added"]


def test_an_oversized_unrooted_component_is_refused() -> None:
    graph = _graph(PREFIXES + _loops(501))
    with pytest.raises(ValueError, match="too large"):
        compare_graphs(graph, graph)


def test_removing_one_of_two_repeated_blank_edges_is_refused() -> None:
    base = _graph(PREFIXES + ':A :p [ :name "name" ], [ :name "name" ] .')
    head = _graph(PREFIXES + ':A :p [ :name "name" ] .')
    with pytest.raises(ValueError, match="repeated indistinguishable"):
        compare_graphs(base, head)


def test_undecided_filter_includes_pending_marks(result: CompareResult) -> None:
    from dataclasses import replace

    from ontokit.services.compare_service import DecisionMark

    item = result.items[0]
    assert CompareFilters(decision=["undecided"]).matches(
        replace(item, decision=DecisionMark("pending"))
    )
    assert CompareFilters(decision=["pending"]).matches(
        replace(item, decision=DecisionMark("pending"))
    )


def test_a_sharing_change_beside_repeated_blank_nodes_is_refused() -> None:
    base = _graph(PREFIXES + "_:x :p _:s . _:y :p _:s .")
    head = _graph(PREFIXES + "_:x :p _:s . _:y :p _:t .")
    with pytest.raises(ValueError, match="shares a blank node"):
        compare_graphs(base, head)
    with pytest.raises(ValueError, match="shares a blank node"):
        compare_graphs(head, base)


def test_a_repeated_blank_node_with_a_second_reference_is_refused() -> None:
    repeated = ":A :p _:a, _:b . _:a :q 1 . _:b :q 1 . "
    base = _graph(PREFIXES + repeated + ":B :s _:a .")
    head = _graph(PREFIXES + repeated + ':B :s [ :q 1 ] . :A rdfs:label "x" .')
    with pytest.raises(ValueError, match="shares a blank node"):
        compare_graphs(base, head)


def test_a_cycle_that_shares_a_rooted_blank_node_is_refused() -> None:
    base = _graph(PREFIXES + "_:c :q _:c ; :p _:s . _:r :q _:s .")
    head = _graph(PREFIXES + "_:c :q _:c ; :p _:s . _:r :q _:s ; :p _:s .")
    with pytest.raises(ValueError, match="shares a blank node"):
        compare_graphs(base, head)

