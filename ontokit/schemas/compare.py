"""Pydantic schemas for the entity-level compare endpoint."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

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
CompareOrigin = Literal["human", "ai", "ai_edited"]


class CompareValue(BaseModel):
    """One side of a change: a literal, an IRI, or a canonical blank-node rendering."""

    model_config = ConfigDict(from_attributes=True)

    kind: Literal["literal", "iri", "blank"]
    value: str
    language: str | None = None
    datatype: str | None = None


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


class CompareSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    by_change_type: dict[str, int]
    by_language: dict[str, int]
    by_origin: dict[str, int]
    entities_changed: int
    total_changes: int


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
