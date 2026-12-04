"""Server-owned ledger of statements an AI proposed, one row per statement."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from ontokit.core.database import Base


class AIProposedStatement(Base):
    """One statement an AI run proposed to add to or remove from a branch.

    ``statement_hash`` is ``compare_service.statement_hash`` over the subject,
    predicate, and object, so a compare item finds its row by one indexed
    equality; ``subject``, ``predicate`` and ``language`` name the slot, so an
    edited value still finds the proposal it came from.
    """

    __tablename__ = "ai_proposed_statements"
    __table_args__ = (
        Index("ix_ai_statements_project_hash", "project_id", "statement_hash"),
        Index("ix_ai_statements_project_subject", "project_id", "subject"),
        Index("ix_ai_statements_project_batch", "project_id", "batch_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    batch_id: Mapped[UUID]
    branch: Mapped[str] = mapped_column(String(255))
    action: Mapped[str] = mapped_column(String(10))
    subject: Mapped[str] = mapped_column(String(2000))
    predicate: Mapped[str] = mapped_column(String(2000))
    object_kind: Mapped[str] = mapped_column(String(10))
    object_value: Mapped[str] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String(35))
    datatype: Mapped[str | None] = mapped_column(String(2000))
    statement_hash: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(30))
    model: Mapped[str | None] = mapped_column(String(255))
    user_id: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
