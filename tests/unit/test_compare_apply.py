"""Tests for applying accepted compare changes to the base graph."""

from __future__ import annotations

from dataclasses import replace

import pytest
from rdflib import Graph
from rdflib.compare import isomorphic

from ontokit.services.compare_decision_closure import plan_decisions
from ontokit.services.compare_decision_service import DecisionInput
from ontokit.services.compare_service import (
    ApplyError,
    ChangeValue,
    CompareItem,
    DecisionMark,
    apply_accepted,
    canonical_statements,
    compare_graphs,
)
from tests.unit.test_compare_service import BASE, HEAD, PREFIXES


def _graph(text: str) -> Graph:
    graph = Graph()
    graph.parse(data=text, format="turtle")
    return graph


@pytest.fixture
def graphs() -> tuple[Graph, Graph]:
    head = HEAD.replace(
        "owl:someValuesFrom :Party ] .",
        "owl:allValuesFrom :Party ] .\n:Party rdfs:subClassOf [ owl:unionOf ( :Document :Agreement ) ] .",
    )
    return _graph(BASE), _graph(head)


def _ids(items: list[CompareItem]) -> set[str]:
    return {item.change_id for item in items}


def test_accepting_everything_reproduces_the_head(graphs: tuple[Graph, Graph]) -> None:
    base, head = graphs
    items = compare_graphs(base, head).items
    kinds = {(i.before or i.after).kind for i in items}  # type: ignore[union-attr]
    assert kinds == {"literal", "iri", "blank"}
    result = apply_accepted(base, head, items)
    assert canonical_statements(result) == canonical_statements(head)


def test_accepting_nothing_keeps_the_base(graphs: tuple[Graph, Graph]) -> None:
    base, head = graphs
    assert canonical_statements(apply_accepted(base, head, [])) == canonical_statements(base)


def test_accepting_a_subset_yields_exactly_that_subset(graphs: tuple[Graph, Graph]) -> None:
    base, head = graphs
    items = compare_graphs(base, head).items
    chosen = [
        i
        for i in items
        if i.change_type in {"label_added", "definition_changed", "axiom_added", "edge_removed"}
        or i.change_type == "edge_added"
        and i.after is not None
        and i.after.kind == "blank"
    ]
    assert len({i.change_type for i in chosen}) == 5
    result = apply_accepted(base, head, chosen)
    assert _ids(compare_graphs(base, result).items) == _ids(chosen)


@pytest.mark.parametrize(
    "declaration_and_edge",
    [
        "a owl:Class ; rdfs:subClassOf [ a owl:Restriction ; owl:onProperty :p ;"
        " owl:someValuesFrom :B ]",
        "a owl:ObjectProperty ; rdfs:range :B",
    ],
)
def test_accepting_only_entity_removal_drops_its_statements(declaration_and_edge: str) -> None:
    base = _graph(
        PREFIXES
        + f':A {declaration_and_edge} ; rdfs:label "A"@en .\n'
        + ":B a owl:Class ; rdfs:seeAlso :A .\n"
    )
    head = _graph(PREFIXES + ":B a owl:Class .\n")
    comparison = compare_graphs(base, head)
    (declaration,) = (item for item in comparison.items if item.change_type == "entity_removed")
    plan = plan_decisions(
        comparison.items, comparison.hierarchy, [DecisionInput(declaration.change_id, "accepted")]
    )
    accepted = [item for item in comparison.items if item.change_id in plan.inputs]
    expected = _graph(PREFIXES + ":B a owl:Class ; rdfs:seeAlso :A .\n")
    assert isomorphic(apply_accepted(base, head, accepted), expected)


def test_edited_value_replaces_the_proposal(graphs: tuple[Graph, Graph]) -> None:
    base, head = graphs
    items = compare_graphs(base, head).items
    (changed,) = [i for i in items if i.change_type == "definition_changed"]
    edited = replace(
        changed,
        decision=DecisionMark(
            "accepted", edited_value=ChangeValue("literal", "An enforceable agreement.", "en")
        ),
    )
    result = apply_accepted(base, head, [edited])
    (after,) = compare_graphs(base, result).items
    assert after.change_type == "definition_changed"
    assert after.after is not None and after.after.value == "An enforceable agreement."
    assert after.after.language == "en"


def test_missing_head_statement_is_an_error(graphs: tuple[Graph, Graph]) -> None:
    base, head = graphs
    items = compare_graphs(base, head).items
    added = next(i for i in items if i.change_type == "label_added")
    with pytest.raises(ApplyError):
        apply_accepted(base, base, [added])


def test_removing_a_declaration_preserves_rejected_label_removal() -> None:
    base = _graph(PREFIXES + ':A a owl:Class ; rdfs:label "Keep me" .')
    head = _graph(PREFIXES)
    removal = next(i for i in compare_graphs(base, head).items if i.change_type == "entity_removed")

    expected = _graph(PREFIXES + ':A rdfs:label "Keep me" .')
    assert isomorphic(apply_accepted(base, head, [removal]), expected)


def test_removing_blank_root_preserves_shared_descendant() -> None:
    base = _graph(PREFIXES + ':A :p [ :q _:child ] . :B :p _:child . _:child :value "keep" .')
    head = _graph(PREFIXES + ':B :p [ :value "keep" ] .')
    items = compare_graphs(base, head).items
    assert len(items) == 1
    assert isomorphic(apply_accepted(base, head, items), head)


def test_adding_edges_preserves_shared_blank_node_identity() -> None:
    base = _graph(PREFIXES)
    head = _graph(PREFIXES + ':A :p _:shared . :B :p _:shared . _:shared :value "keep" .')
    assert isomorphic(apply_accepted(base, head, compare_graphs(base, head).items), head)


def test_rdf_nil_predicate_and_value_are_a_named_triple() -> None:
    empty = _graph(PREFIXES)
    named = _graph(PREFIXES + ":A rdf:nil rdf:nil .")
    for base, head in ((empty, named), (named, empty)):
        assert isomorphic(apply_accepted(base, head, compare_graphs(base, head).items), head)


def test_review_serialization_preserves_absolute_iris_and_is_repeatable() -> None:
    from ontokit.git import serialize_deterministic

    text = """
        <https://example.test/ontology> a <http://www.w3.org/2002/07/owl#Ontology> .
        <https://example.test/ontology/Thing> <urn:property> _:shared .
        <urn:other> <urn:property> _:shared .
        _:shared <urn:label> "Shared" .
    """
    expected = _graph(text)
    serialized = serialize_deterministic(expected)
    assert isomorphic(_graph(serialized), expected)
    assert serialized == serialize_deterministic(_graph(text))


def test_adding_a_second_owner_reuses_the_retained_blank_node() -> None:
    base = _graph(PREFIXES + ':A :p [ :name "shared" ] .')
    head = _graph(PREFIXES + ':A :p _:shared . :B :p _:shared . _:shared :name "shared" .')
    (added,) = compare_graphs(base, head).items
    assert isomorphic(apply_accepted(base, head, [added]), head)


def test_new_edge_reuses_a_nested_blank_node_from_a_retained_axiom() -> None:
    base = _graph(PREFIXES + ':A :p [ :q [ :name "shared" ] ] .')
    head = _graph(PREFIXES + ':A :p [ :q _:shared ] . :B :p _:shared . _:shared :name "shared" .')
    (added,) = compare_graphs(base, head).items
    assert isomorphic(apply_accepted(base, head, [added]), head)


def test_turtle_uses_stable_prefixes_when_input_order_changes() -> None:
    from ontokit.git import serialize_deterministic

    statements = [
        '<urn:thing> <https://many.example/first/name> "Z" .',
        '<urn:thing> <https://many.example/second/name> "A" .',
        '<urn:other> <https://many.example/third/name> "B" .',
    ]
    one = _graph("\n".join(statements))
    two = _graph("\n".join(reversed(statements)))
    assert isomorphic(one, two)
    assert serialize_deterministic(one) == serialize_deterministic(two)


def test_apply_refuses_a_new_reference_into_a_repeated_structure() -> None:
    base = _graph(PREFIXES + ":A :p _:a, _:b . _:a :q 1 . _:b :q 1 .")
    head = _graph(PREFIXES + ":A :p _:a, _:b . _:a :q 1 . _:b :q 1 . :B :p _:a .")
    # The new reference singles out one of two equal copies; compare refuses
    # before a reviewer could accept a change that apply cannot place.
    with pytest.raises(ValueError, match="shares a blank node"):
        compare_graphs(base, head)


def test_equal_siblings_are_not_paired_when_one_is_shared() -> None:
    shared = ":A :p [ :q _:x, _:y ] . _:x :r 1 . _:y :r 1 . :C :s _:x ."
    base = _graph(PREFIXES + shared)
    head = _graph(PREFIXES + shared + " :B :t _:y .")
    with pytest.raises(ValueError, match="indistinguishable blank-node descendants"):
        apply_accepted(base, head, compare_graphs(base, head).items)


def test_apply_copies_an_unshared_addition_beside_a_repeated_structure() -> None:
    base = _graph(PREFIXES + ":A :p _:a, _:b . _:a :q 1 . _:b :q 1 .")
    head = _graph(PREFIXES + ":A :p _:a, _:b . _:a :q 1 . _:b :q 1 . :B :p [ :q 1 ] .")
    items = compare_graphs(base, head).items
    assert isomorphic(apply_accepted(base, head, items), head)


def test_apply_keeps_unchanged_repeated_and_cyclic_blank_structures() -> None:
    from rdflib.compare import isomorphic

    quirks = (
        ':A :p [ :name "name" ], [ :name "name" ] .\n'
        '_:a :p _:b . _:b :p _:a ; :name "loop" .\n'
        ":B :p [ :q [ :r 1 ], [ :r 1 ] ] .\n"
    )
    base = _graph(PREFIXES + quirks)
    head = _graph(PREFIXES + quirks + ':A rdfs:label "A"@en ; :p [ :name "new" ] .')
    items = compare_graphs(base, head).items
    assert {i.change_type for i in items} == {"label_added", "edge_added"}
    assert isomorphic(apply_accepted(base, head, items), head)
