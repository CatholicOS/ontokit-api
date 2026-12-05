from rdflib import Graph

from ontokit.services.compare_service import CompareFilters, compare_graphs

NS = "https://example.org/review/"
PREFIXES = """
@prefix : <https://example.org/review/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
"""


def graph(body: str) -> Graph:
    return Graph().parse(data=PREFIXES + body, format="turtle")


def test_subtrees_deduplicate_multiple_inheritance_and_terminate_on_cycles() -> None:
    ontology = graph("""
        :A rdfs:subClassOf :B .
        :B rdfs:subClassOf :A .
        :Left rdfs:subClassOf :A .
        :Right rdfs:subClassOf :A .
        :Leaf rdfs:subClassOf :Left, :Right .
    """)
    hierarchy = compare_graphs(ontology, ontology).hierarchy
    assert hierarchy.descendants(NS + "A") == {NS + x for x in ("A", "B", "Left", "Right", "Leaf")}
    for parent in ("Left", "Right"):
        assert hierarchy.descendants(NS + parent) == {NS + parent, NS + "Leaf"}


def test_removed_and_added_classes_use_their_respective_parents() -> None:
    base = graph(":Gone a owl:Class ; rdfs:subClassOf :Old .")
    head = graph(":New a owl:Class ; rdfs:subClassOf :Current .")
    hierarchy = compare_graphs(base, head).hierarchy
    assert hierarchy.descendants(NS + "Old") == {NS + "Gone", NS + "Old"}
    assert hierarchy.descendants(NS + "Current") == {NS + "New", NS + "Current"}
    assert hierarchy.descendants(NS + "Unknown") == set()


def test_subtree_filters_match_moves_at_either_placement() -> None:
    base = graph(':Child a owl:Class ; rdfs:subClassOf :Old ; rdfs:label "Before" .')
    head = graph(':Child a owl:Class ; rdfs:subClassOf :New ; rdfs:label "After" .')
    result = compare_graphs(base, head)
    old = CompareFilters(subtree=NS + "Old", hierarchy=result.hierarchy)
    new = CompareFilters(subtree=NS + "New", hierarchy=result.hierarchy)
    assert {item.change_type for item in result.items if old.matches(item)} == {
        "parent_added",
        "parent_removed",
    }
    assert {item.change_type for item in result.items if new.matches(item)} == {
        "parent_added",
        "parent_removed",
        "label_changed",
    }
