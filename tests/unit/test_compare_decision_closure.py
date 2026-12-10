from dataclasses import replace
from statistics import median
from time import perf_counter

import pytest
from rdflib import RDFS

from ontokit.schemas.compare import DecisionOrphan
from ontokit.services.compare_decision_closure import plan_decisions
from ontokit.services.compare_decision_service import DecisionInput
from ontokit.services.compare_service import DecisionMark, compare_graphs
from tests.unit.test_compare_hierarchy import graph


@pytest.mark.parametrize(
    ("declaration_type", "owned_edge", "related_property"),
    [("Class", "subClassOf", RDFS.subClassOf), ("ObjectProperty", "range", RDFS.range)],
)
def test_accepting_entity_removal_closes_its_own_live_removals(
    declaration_type: str, owned_edge: str, related_property: str
) -> None:
    result = compare_graphs(
        graph(f"""
            :Target a owl:{declaration_type} ; rdfs:label "Target"@en, "Historic"@es ;
                rdfs:{owned_edge} :Root .
            :Other a owl:Class ; rdfs:seeAlso :Target .
        """),
        graph(":Other a owl:Class ."),
    )
    declaration = next(item for item in result.items if item.change_type == "entity_removed")
    rejected = next(item for item in result.items if item.language == "en")
    rejected.decision = DecisionMark("rejected")
    historical = next(item for item in result.items if item.language == "es")
    historical.decision = DecisionMark("rejected", state="superseded", superseded_by="a" * 32)
    owned = next(item for item in result.items if item.property == str(related_property))

    plan = plan_decisions(
        result.items, result.hierarchy, [DecisionInput(declaration.change_id, "accepted")]
    )

    assert set(plan.inputs) == {declaration.change_id, rejected.change_id, owned.change_id}
    assert {item.change_id for item in plan.closure} == {rejected.change_id, owned.change_id}
    assert {entry.decision for entry in plan.inputs.values()} == {"accepted"}
    assert plan.reverses_rejections == [rejected]
    assert plan.will_overwrite == 1
    assert rejected.decision.decision == "rejected"
    assert historical.decision.state == "superseded"


def test_accepting_dependent_requires_reversing_its_rejected_declaration() -> None:
    result = compare_graphs(graph(""), graph(':A a owl:Class ; rdfs:label "A"@es .'))
    declaration, label = result.items
    declaration = replace(declaration, decision=DecisionMark("rejected"))
    plan = plan_decisions(
        [declaration, label], result.hierarchy, [DecisionInput(label.change_id, "accepted")]
    )
    assert set(plan.inputs) == {label.change_id, declaration.change_id}
    assert plan.closure == [declaration]
    assert plan.reverses_rejections == [declaration]
    assert plan.will_overwrite == 1


def test_rejecting_new_class_reports_inbound_reference_without_writing_it() -> None:
    result = compare_graphs(
        graph(":Old a owl:Class ."),
        graph("""
            :Old a owl:Class ; rdfs:seeAlso :A .
            :A a owl:Class ; rdfs:label "A"@en, "A"@es ; rdfs:subClassOf :Old .
        """),
    )
    items = [
        replace(item, decision=DecisionMark("accepted", edited_value=item.after))
        if item.language == "es"
        else item
        for item in result.items
    ]
    declaration = next(item for item in items if item.change_type == "entity_added")
    plan = plan_decisions(
        items, result.hierarchy, [DecisionInput(declaration.change_id, "rejected")]
    )
    assert len(plan.closure) == 3
    assert len(plan.inputs) == 4
    assert [item.property for item in plan.preview_only] == [
        "http://www.w3.org/2000/01/rdf-schema#seeAlso"
    ]
    assert {entry.decision for entry in plan.inputs.values()} == {"rejected"}
    assert [item.language for item in plan.overrides_acceptances] == ["es"]


def test_accepting_and_undoing_either_half_of_a_move_pairs_the_marks() -> None:
    result = compare_graphs(
        graph(":A a owl:Class ; rdfs:subClassOf :Old ."),
        graph(":A a owl:Class ; rdfs:subClassOf :New ."),
    )
    added, removed = result.items
    for decision in ("accepted", "pending"):
        plan = plan_decisions(
            result.items, result.hierarchy, [DecisionInput(added.change_id, decision)]
        )
        assert plan.closure == [removed]
        assert {entry.decision for entry in plan.inputs.values()} == {decision}


def test_rejecting_declaration_does_not_preview_an_override_of_superseded_history() -> None:
    result = compare_graphs(graph(""), graph(':A a owl:Class ; rdfs:label "A"@es .'))
    declaration, label = result.items
    label = replace(
        label,
        decision=DecisionMark("accepted", state="superseded", superseded_by="a" * 32),
    )
    plan = plan_decisions(
        [declaration, label], result.hierarchy, [DecisionInput(declaration.change_id, "rejected")]
    )
    assert set(plan.inputs) == {declaration.change_id}
    assert plan.closure == []
    assert plan.overrides_acceptances == []
    assert plan.will_overwrite == 0


def test_parent_rejection_reports_only_the_class_losing_its_last_placement() -> None:
    result = compare_graphs(
        graph(":Root a owl:Class . :Moved a owl:Class ; rdfs:subClassOf :Root ."),
        graph("""
            :Root a owl:Class .
            :Parent a owl:Class ; rdfs:subClassOf :Root .
            :Child a owl:Class ; rdfs:subClassOf :Parent .
            :Shared a owl:Class ; rdfs:subClassOf :Parent, :Root .
            :Moved a owl:Class ; rdfs:subClassOf :Parent .
        """),
    )
    parent = next(
        item
        for item in result.items
        if item.entity.label == "Parent" and item.change_type == "entity_added"
    )
    plan = plan_decisions(
        result.items, result.hierarchy, [DecisionInput(parent.change_id, "rejected")]
    )
    assert [orphan.label for orphan in plan.orphans] == ["Child"]
    assert [parent.label for parent in plan.orphans[0].suggested_parents] == ["Root"]


def test_5000_change_orphan_planning_budget() -> None:
    base = graph(":Root a owl:Class .")
    draft = ":Root a owl:Class . :Parent a owl:Class ; rdfs:subClassOf :Root . "
    draft += "".join(f":Child{i:03} a owl:Class ; rdfs:subClassOf :Parent . " for i in range(200))
    draft += "".join(f':Root rdfs:comment "Note {i}" . ' for i in range(4598))
    result = compare_graphs(base, graph(draft))
    assert len(result.items) == 5_000
    parent = next(
        item
        for item in result.items
        if item.entity.label == "Parent" and item.change_type == "entity_added"
    )
    times = []
    for _ in range(6):
        start = perf_counter()
        plan = plan_decisions(
            result.items, result.hierarchy, [DecisionInput(parent.change_id, "rejected")]
        )
        payload = [
            DecisionOrphan.model_validate(orphan).model_dump_json() for orphan in plan.orphans
        ]
        times.append(perf_counter() - start)
        assert len(payload) == 200
        assert len(plan.inputs) == 202
    warm_median = median(times[1:])
    print(f"5,000 changes, 200 orphans: first={times[0]:.3f}s warm median={warm_median:.3f}s")
    assert warm_median < 0.15
