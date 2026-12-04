"""Reviewer marks on individual compare changes."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from ontokit.core.database import Base

DECISIONS = ("accepted", "rejected", "pending")


class CompareLedgerRevision(Base):
    """Transactional revision of the ledgers that determine a project's compare pages."""

    __tablename__ = "compare_ledger_revisions"

    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    generation: Mapped[int] = mapped_column(BigInteger)


class CompareDecision(Base):
    """One reviewer mark on one ``change_id`` of a base and head pair.

    Marks key on the refs as the client named them (usually branch names), so
    they survive new commits on the head. ``base_sha`` and ``head_sha`` record
    the commits the reviewer saw. The change ID and dependency fingerprint
    identify the reviewed content, and only an explicit revise links a replacement.
    """

    __tablename__ = "compare_decisions"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "base_ref", "head_ref", "change_id", name="uq_compare_decisions_change"
        ),
        CheckConstraint(
            "decision IN ('accepted', 'rejected', 'pending')", name="ck_compare_decisions_decision"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    base_ref: Mapped[str] = mapped_column(String(255))
    head_ref: Mapped[str] = mapped_column(String(255))
    change_id: Mapped[str] = mapped_column(String(32))
    decision: Mapped[str] = mapped_column(String(10))
    edited_value: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    comment: Mapped[str | None] = mapped_column(Text)
    dependency_fingerprint: Mapped[dict[str, list[str]] | None] = mapped_column(JSON)
    superseded_by: Mapped[str | None] = mapped_column(String(32))
    base_sha: Mapped[str] = mapped_column(String(64))
    head_sha: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(255))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
