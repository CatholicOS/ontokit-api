from dataclasses import replace
from time import perf_counter

from rdflib import Graph, URIRef
from rdflib.namespace import OWL, RDF, RDFS

from ontokit.services.compare_service import CompareFilters, DecisionMark, compare_graphs
from ontokit.services.compare_tree_service import ReviewTree
from tests.unit.test_compare_hierarchy import NS, graph


def test_pruned_roots_count_distinct_descendants_and_keep_decided_rows() -> None:
    base = graph("""
        :Area a owl:Class ; rdfs:label "Area of Law" .
        :Other a owl:Class .
        :Left rdfs:subClassOf :Area .
        :Right rdfs:subClassOf :Area .
        :Shared rdfs:subClassOf :Left, :Right .
    """)
    head = base + graph(':Left rdfs:label "L" . :Right rdfs:label "R" . :Shared rdfs:label "S" .')
    result = compare_graphs(base, head)
    tree = ReviewTree(result.hierarchy, result.items, "class", CompareFilters())
    (root,) = tree.level(None)
    assert root.label == "Area of Law"
    assert root.has_children
    assert (root.counts.matching, root.counts.undecided, root.counts.self_matching) == (3, 3, 0)
    assert [node.counts.matching for node in tree.level(NS + "Area")] == [2, 2]

    decided = [replace(item, decision=DecisionMark("accepted")) for item in result.items]
    tree = ReviewTree(result.hierarchy, decided, "class", CompareFilters())
    (root,) = tree.level(None)
    assert (root.counts.matching, root.counts.undecided) == (3, 0)


def test_moved_row_counts_its_move_and_removed_row_uses_base() -> None:
    common = ':Design a owl:Class ; rdfs:label "Industrial Design" . :Patent a owl:Class ; rdfs:label "Patent Law" .'
    base = graph(
        common
        + """
        :Child a owl:Class ; rdfs:subClassOf :Design .
        :Gone a owl:Class ; rdfs:subClassOf :Patent .
    """
    )
    head = graph(common + ':Child a owl:Class ; rdfs:subClassOf :Patent ; rdfs:label "Child" .')
    result = compare_graphs(base, head)
    tree = ReviewTree(result.hierarchy, result.items, "class", CompareFilters())
    assert [node.label for node in tree.level(None)] == ["Industrial Design", "Patent Law"]
    (ghost,) = tree.level(NS + "Design")
    moved, removed = tree.level(NS + "Patent")
    assert ghost.status == "moved_from"
    assert ghost.moved_to == [NS + "Patent"]
    assert ghost.counts.self_matching == 0 and not ghost.has_children
    assert moved.status == "moved" and moved.moved_from == [NS + "Design"]
    assert moved.counts.self_matching == 2
    assert removed.status == "removed" and removed.counts.matching == 2
    assert tree.structure.locate(NS + "Child") == [
        [NS + "Patent", NS + "Child"],
        [NS + "Design", NS + "Child"],
    ]
    active_move, path = tree.step(None, "next")
    assert active_move is not None and active_move.change_type == "parent_added"
    assert path == [NS + "Design", NS + "Child"]


def test_pure_move_is_visible_at_both_parents_and_counted_once() -> None:
    common = """
        :Old rdfs:subClassOf :Root .
        :New rdfs:subClassOf :Root .
        :Other rdfs:subClassOf :Root .
    """
    base = graph(common + ":Moved rdfs:subClassOf :Old .")
    head = graph(common + ":Moved rdfs:subClassOf :New, :Other .")
    result = compare_graphs(base, head)
    filters = CompareFilters(change_type=["parent_added"], origin=["ai"])
    items = [replace(item, origin="ai", decision=DecisionMark("rejected")) for item in result.items]
    tree = ReviewTree(result.hierarchy, items, "class", filters)
    (root,) = tree.level(None)
    (moved,) = tree.level(NS + "New")
    (also_moved,) = tree.level(NS + "Other")
    (ghost,) = tree.level(NS + "Old")
    assert moved == also_moved
    assert (moved.status, ghost.status) == ("moved", "moved_from")
    assert (moved.counts.self_matching, moved.counts.self_rejected, moved.counts.self_ai) == (
        1,
        1,
        1,
    )
    assert ghost.counts.matching == 0
    assert (root.counts.matching, root.counts.rejected, root.counts.ai) == (1, 1, 1)
    assert [
        (row.iri, row.counts.matching, row.has_children) for row in tree.level(NS + "Root")
    ] == [
        (NS + "New", 1, True),
        (NS + "Old", 0, True),
        (NS + "Other", 1, True),
    ]
    assert (
        ReviewTree(result.hierarchy, items, "class", CompareFilters(decision=["accepted"])).level(
            None
        )
        == []
    )


def test_counts_use_filtered_current_marks_and_both_ai_origins() -> None:
    base = graph(":Child rdfs:subClassOf :Root .")
    head = base + graph("""
        :Root rdfs:label "Root" .
        :Child rdfs:label "Child" ;
            rdfs:comment "accepted", "rejected", "pending", "stale", "superseded" .
    """)
    result = compare_graphs(base, head)
    marks = {
        "accepted": ("ai_edited", DecisionMark("accepted")),
        "rejected": ("ai", DecisionMark("rejected")),
        "pending": ("human", DecisionMark("pending")),
        "stale": ("ai", DecisionMark("accepted", state="stale")),
        "superseded": ("human", DecisionMark("rejected", state="superseded")),
    }
    items = []
    for item in result.items:
        assert item.after is not None
        origin, decision = marks.get(item.after.value, ("human", None))
        items.append(replace(item, origin=origin, decision=decision))

    tree = ReviewTree(result.hierarchy, items, "class", CompareFilters())
    (root,) = tree.level(None)
    assert root.counts.model_dump() == {
        "matching": 7,
        "undecided": 3,
        "accepted": 1,
        "rejected": 1,
        "ai": 3,
        "self_matching": 1,
        "self_undecided": 1,
        "self_accepted": 0,
        "self_rejected": 0,
        "self_ai": 0,
        "needs_parent": 0,
        "self_needs_parent": 0,
    }
    filters = CompareFilters(origin=["ai", "ai_edited"], decision=["accepted", "needs_renewal"])
    (child,) = ReviewTree(result.hierarchy, items, "class", filters).level(NS + "Root")
    assert child.counts.model_dump() == {
        "matching": 2,
        "undecided": 0,
        "accepted": 1,
        "rejected": 0,
        "ai": 2,
        "self_matching": 2,
        "self_undecided": 0,
        "self_accepted": 1,
        "self_rejected": 0,
        "self_ai": 2,
        "needs_parent": 0,
        "self_needs_parent": 0,
    }


def test_partially_marked_move_counts_as_one_undecided_unit() -> None:
    result = compare_graphs(
        graph(":Moved rdfs:subClassOf :Old ."),
        graph(":Moved rdfs:subClassOf :New ."),
    )
    items = [
        replace(item, decision=DecisionMark("accepted"), origin="ai")
        if item.change_type == "parent_removed"
        else item
        for item in result.items
    ]
    human = ReviewTree(result.hierarchy, items, "class", CompareFilters(origin=["human"]))
    all_origins = ReviewTree(result.hierarchy, items, "class", CompareFilters())
    (moved,) = human.level(NS + "New")
    (moved_unfiltered,) = all_origins.level(NS + "New")
    assert moved.counts.self_matching == moved.counts.self_undecided == 1
    assert moved.counts.self_accepted == moved.counts.self_rejected == 0
    assert moved.counts.self_ai == 0
    assert moved_unfiltered.counts.self_ai == moved_unfiltered.counts.self_undecided == 1


def test_properties_and_anonymous_axioms_use_their_own_placement() -> None:
    base = graph(":Parent a owl:ObjectProperty . :Child rdfs:subPropertyOf :Parent .")
    head = base + graph("""
        :Child rdfs:label "Child" .
        [] a owl:AllDisjointClasses ; owl:members (:One :Two) .
    """)
    result = compare_graphs(base, head)
    tree = ReviewTree(result.hierarchy, result.items, "property", CompareFilters())
    (root,) = tree.level(None)
    assert (root.iri, root.entity_type) == (NS + "Parent", "object_property")
    assert root.counts.matching == 1
    assert tree.unplaced.matching == tree.unplaced.undecided == 1
    assert tree.structure.locate(NS + "Child") == [[NS + "Parent", NS + "Child"]]


def test_step_preserves_tree_order_and_anchor_across_decisions() -> None:
    base = graph("""
        :Root a owl:Class ; rdfs:label "Z root" .
        :Alpha rdfs:subClassOf :Root .
        :Beta rdfs:subClassOf :Root .
    """)
    head = base + graph("""
        :Root rdfs:label "Raíz"@es .
        :Alpha rdfs:label "Alpha"@en .
        :Beta rdfs:label "Beta"@en .
    """)
    result = compare_graphs(base, head)
    items = [
        replace(
            item,
            decision=DecisionMark("accepted" if item.entity.iri == NS + "Alpha" else "pending"),
        )
        for item in result.items
    ]
    tree = ReviewTree(result.hierarchy, items, "class", CompareFilters(decision=["undecided"]))
    root, path = tree.step(None, "next")
    assert root is not None and path == [NS + "Root"]
    assert tree.step(root.change_id, "prev") == (None, [])
    beta, path = tree.step(root.change_id, "next")
    assert beta is not None and path == [NS + "Root", NS + "Beta"]
    assert tree.step(beta.change_id, "next") == (None, [])
    alpha = next(item for item in items if item.entity.iri == NS + "Alpha")
    assert tree.step(alpha.change_id, "next")[0] == beta


def test_roots_call_scales_to_18000_classes() -> None:
    base = Graph()
    head = Graph()
    for i in range(18_000):
        entity = URIRef(f"{NS}C{i}")
        base.add((entity, RDF.type, OWL.Class))
        if i:
            base.add((entity, RDFS.subClassOf, URIRef(f"{NS}C{(i - 1) // 3}")))
    head += base
    head += graph(" ".join(f':C{i} rdfs:label "Classe {i}"@fr .' for i in range(16_000, 18_000)))
    result = compare_graphs(base, head)
    start = perf_counter()
    tree = ReviewTree(result.hierarchy, result.items, "class", CompareFilters())
    (root,) = tree.level(None)
    assert root.counts.matching == 2_000
    assert perf_counter() - start < 1


def test_subtree_filter_keeps_shared_descendants_on_paths_through_the_scope() -> None:
    base = graph("""
        :A rdfs:subClassOf :Root .
        :B rdfs:subClassOf :Root .
        :Shared rdfs:subClassOf :A, :B .
    """)
    result = compare_graphs(base, base + graph(':Shared rdfs:label "Shared" .'))
    filters = CompareFilters(subtree=NS + "B", hierarchy=result.hierarchy)
    tree = ReviewTree(result.hierarchy, result.items, "class", filters)

    (branch,) = tree.level(NS + "Root")
    assert branch.iri == NS + "B"
    assert branch.counts.matching == 1
    assert tree.level(NS + "A") == []
    assert tree.step(None, "next")[1] == [NS + "Root", NS + "B", NS + "Shared"]


def test_subtree_filter_does_not_show_ghost_at_other_removed_parent() -> None:
    base = graph(":Moved rdfs:subClassOf :A, :B .")
    head = graph(":Moved rdfs:subClassOf :C .")
    result = compare_graphs(base, head)
    filters = CompareFilters(subtree=NS + "B", hierarchy=result.hierarchy)
    tree = ReviewTree(result.hierarchy, result.items, "class", filters)
    (root,) = tree.level(None)
    assert root.iri == NS + "B"
    (ghost,) = tree.level(NS + "B")
    assert ghost.status == "moved_from"
    assert ghost.counts.matching == 0
    assert tree.step(None, "next")[1] == [NS + "B", NS + "Moved"]

    new_scope = CompareFilters(subtree=NS + "C", hierarchy=result.hierarchy)
    tree = ReviewTree(result.hierarchy, result.items, "class", new_scope)
    (root,) = tree.level(None)
    assert root.iri == NS + "C"
    assert root.counts.matching == 1
    (moved,) = tree.level(NS + "C")
    assert moved.status == "moved"
    assert moved.counts.self_undecided == 1
    assert tree.step(None, "next")[1] == [NS + "C", NS + "Moved"]
