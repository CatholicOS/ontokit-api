from dataclasses import replace

from ontokit.services.compare_decision_closure import plan_decisions
from ontokit.services.compare_decision_service import DecisionInput
from ontokit.services.compare_service import DecisionMark, compare_graphs
from tests.unit.test_compare_hierarchy import graph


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


def test_rejecting_new_class_pulls_in_four_dependents_and_preserves_other_marks() -> None:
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
    assert len(plan.closure) == 4
    assert len(plan.inputs) == 5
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
