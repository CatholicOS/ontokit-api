"""Pydantic schemas for the entity-level compare endpoint."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ontokit.models.pull_request import PRStatus

CompareChangeType = Literal[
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
CompareIRI = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9+.-]*:[^\s\x00]*$")]
CompareOrigin = Literal["human", "ai", "ai_edited"]
DecisionValue = Literal["accepted", "rejected", "pending"]
DecisionFilter = Literal["accepted", "rejected", "pending", "undecided", "needs_renewal"]
DecisionState = Literal["current", "stale", "superseded"]


class CompareValue(BaseModel):
    """One side of a change: a literal, an IRI, or a canonical blank-node rendering."""

    model_config = ConfigDict(from_attributes=True)

    kind: Literal["literal", "iri", "blank"]
    value: str
    language: str | None = None
    datatype: str | None = None


class SupersededDecision(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    change_id: str
    decision: DecisionValue
    edited_value: CompareValue | None = None


class CompareEntity(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    iri: str
    type: str | None = None
    label: str


class CompareItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    change_id: str = Field(description="Stable for the same base and head commits.")
    entity: CompareEntity
    change_type: CompareChangeType
    property: str = Field(description="Predicate IRI; empty for anonymous axioms.")
    language: str | None = None
    before: CompareValue | None = None
    after: CompareValue | None = None
    origin: CompareOrigin = "human"
    batch_id: str | None = None
    depends_on: str | None = Field(
        default=None,
        description="change_id of the entity_added item this change needs, if any.",
    )
    depends_on_ids: list[str] = Field(
        default_factory=list,
        description="IDs of new declaration changes this item depends on.",
    )
    decision: CompareDecisionMark | None = None
    supersedes: SupersededDecision | None = None
    needs_parent: bool = False


class ComparePullRequest(BaseModel):
    id: str
    number: int
    branch: str
    status: PRStatus


class CompareSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    by_change_type: dict[str, int]
    by_language: dict[str, int]
    by_origin: dict[str, int]
    entities_changed: int
    total_changes: int
    by_decision: dict[str, int] = Field(default_factory=dict)
    needs_renewal: int = 0
    pull_request: ComparePullRequest | None = None


class CompareResponse(BaseModel):
    base: str
    head: str
    base_sha: str
    head_sha: str
    summary: CompareSummary
    total: int = Field(description="Items matching the filters.")
    items: list[CompareItem]
    next_cursor: str | None = None


class DraftIntakeResponse(BaseModel):
    branch: str = Field(description="The new draft branch.")
    base: str
    base_sha: str
    head_sha: str
    batch_id: str = Field(description="AI batch every recorded statement carries.")
    changes: int = Field(description="Compare items between base and the draft.")
    statements_recorded: int
    compare_url: str


class _DecisionStateFields(BaseModel):
    state: DecisionState = "current"
    superseded_by: str | None = None


class CompareDecisionMark(_DecisionStateFields):
    model_config = ConfigDict(from_attributes=True)

    decision: DecisionValue
    edited_value: CompareValue | None = None
    comment: str | None = None
    user_id: str | None = None
    updated_at: str | None = None


_ChangeId = Annotated[str, StringConstraints(min_length=1, max_length=32, pattern=r"^[0-9a-f]+$")]


class DecisionEntry(BaseModel):
    change_id: _ChangeId
    decision: DecisionValue
    edited_value: str | None = Field(
        default=None,
        max_length=10_000,
        description="Replacement text for a literal change; implies acceptance.",
    )
    comment: str | None = Field(default=None, max_length=4_000)


class _DecisionTarget(BaseModel):
    base: str = Field(min_length=1, max_length=255, pattern=r"^[^\x00]+$")
    head: str = Field(min_length=1, max_length=255, pattern=r"^[^\x00]+$")
    base_sha: str = Field(min_length=7, max_length=64, pattern=r"^[0-9a-f]+$")
    head_sha: str = Field(min_length=7, max_length=64, pattern=r"^[0-9a-f]+$")


class _DecisionWrite(_DecisionTarget):
    reverse_rejections: bool = False
    orphan_policy: Literal["reject_descendants", "reparent", "leave_undecided"] | None = None
    orphan_parent: CompareIRI | None = None

    @model_validator(mode="after")
    def validate_orphan_parent(self) -> _DecisionWrite:
        if self.orphan_parent is not None and self.orphan_policy != "reparent":
            raise ValueError("orphan_parent requires the reparent policy")
        return self


class DecisionSetRequest(_DecisionWrite):
    decisions: list[DecisionEntry] = Field(min_length=1, max_length=500)
    overwrite: bool = Field(
        default=False,
        description=(
            "Confirms a reject_descendants cascade that would overturn accepted marks; "
            "has no other effect on PUT."
        ),
    )


class CompareFilterSet(BaseModel):
    change_type: list[CompareChangeType] = Field(default_factory=list, max_length=50)
    language: list[str] = Field(default_factory=list, max_length=50)
    origin: list[CompareOrigin] = Field(default_factory=list, max_length=3)
    entity_type: list[str] = Field(default_factory=list, max_length=50)
    decision: list[DecisionFilter] = Field(default_factory=list, max_length=5)
    entity: list[CompareIRI] = Field(default_factory=list, max_length=50)
    subtree: CompareIRI | None = None


class BulkDecisionRequest(_DecisionWrite):
    filters: CompareFilterSet
    decision: DecisionValue
    comment: str | None = Field(default=None, max_length=4_000)
    overwrite: bool = False
    expected_count: int | None = Field(default=None, ge=0)


class DecisionPreviewRequest(_DecisionTarget):
    decision: DecisionValue
    change_ids: list[_ChangeId] | None = Field(default=None, min_length=1, max_length=500)
    filters: CompareFilterSet | None = None
    overwrite: bool = False

    @model_validator(mode="after")
    def validate_scope(self) -> DecisionPreviewRequest:
        if (self.change_ids is None) == (self.filters is None):
            raise ValueError("Supply either change_ids or filters")
        if self.decision == "pending" and (self.filters is None or not self.overwrite):
            raise ValueError("Previewing a reset requires filters and overwrite")
        return self


class DecisionPreviewMark(BaseModel):
    change_id: str
    iri: str
    current_decision: DecisionValue | None


class DecisionClosureMark(DecisionPreviewMark):
    label: str


class OrphanParentSuggestion(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    iri: str
    label: str
    reason: str


class DecisionOrphan(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    iri: str
    label: str
    change_ids: list[str]
    added_in_draft: bool
    descendant_count: int
    surviving_parents: list[str]
    suggested_parents: list[OrphanParentSuggestion]


class CascadeOverwrite(BaseModel):
    accepted: int
    rejected: int


class DecisionCascade(BaseModel):
    """What reject_descendants would write beyond the selection and its closure."""

    changes: int
    will_overwrite: CascadeOverwrite


class DecisionPreviewResponse(BaseModel):
    will_change: int
    will_overwrite: int
    closure: list[DecisionClosureMark]
    reverses_rejections: list[DecisionClosureMark]
    overrides_acceptances: list[DecisionPreviewMark]
    multi_parent_entities: int
    orphans: list[DecisionOrphan]
    cascade: DecisionCascade | None = None


class DecisionSetResponse(BaseModel):
    updated: int
    closure_applied: int
    head_sha: str | None = None


class StoredDecision(_DecisionStateFields):
    change_id: str
    decision: DecisionValue
    edited_value: CompareValue | None = None
    comment: str | None = None
    user_id: str | None = None
    updated_at: str | None = None
    base_sha: str
    head_sha: str
    orphaned: bool = Field(description="The change no longer exists between base and head.")


class DecisionListResponse(BaseModel):
    base: str
    head: str
    base_sha: str
    head_sha: str
    items: list[StoredDecision]
    next_cursor: str | None = None


CompareItem.model_rebuild()


class ApplyRequest(BaseModel):
    base: str = Field(min_length=1, max_length=255, pattern=r"^[^\x00]+$")
    head: str = Field(min_length=1, max_length=255, pattern=r"^[^\x00]+$")
    base_sha: str = Field(min_length=7, max_length=64, pattern=r"^[0-9a-f]+$")
    head_sha: str = Field(min_length=7, max_length=64, pattern=r"^[0-9a-f]+$")
    title: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=20_000)


class ApplyLeftOut(BaseModel):
    undecided: int = 0
    stale: int = 0
    superseded: int = 0
    dependency_left_out: int = 0
    needs_parent: int = 0


class ApplyResponse(BaseModel):
    branch: str
    commit_sha: str
    applied: int = Field(description="Accepted changes in the pull request.")
    pull_request_number: int
    pull_request_id: str
    already_existed: bool = Field(description="The pull request was reused or refreshed.")
    left_out: ApplyLeftOut


class ReviseRequest(_DecisionTarget):
    change_id: str = Field(min_length=1, max_length=32, pattern=r"^[0-9a-f]+$")


class RevisePreviousDecision(BaseModel):
    change_id: str
    decision: DecisionValue | None = None


class ReviseResponse(BaseModel):
    head_sha: str
    change: CompareItem
    supersedes: RevisePreviousDecision


ReviewDirection = Literal["next", "prev"]
ReviewNodeStatus = Literal["added", "removed", "changed", "moved", "moved_from", "unchanged"]


class CompareUnplacedCounts(BaseModel):
    matching: int
    undecided: int


class CompareTreeCounts(CompareUnplacedCounts):
    accepted: int
    rejected: int
    ai: int
    self_matching: int
    self_undecided: int
    self_accepted: int
    self_rejected: int
    self_ai: int
    needs_parent: int
    self_needs_parent: int


class CompareTreeNode(BaseModel):
    iri: str
    label: str
    entity_type: str
    status: ReviewNodeStatus
    moved_from: list[str]
    moved_to: list[str]
    has_children: bool
    counts: CompareTreeCounts


class CompareTreeResponse(BaseModel):
    base_sha: str
    head_sha: str
    parent: str | None
    nodes: list[CompareTreeNode]
    unplaced: CompareUnplacedCounts | None = None


class CompareLocateResponse(BaseModel):
    paths: list[list[str]]


class CompareNextResponse(BaseModel):
    change: CompareItem | None
    path: list[str]
