"""Add the statement-level AI proposal ledger.

Revision ID: c0m1p2a3r4e5
Revises: l0m1n2o3p4q5
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c0m1p2a3r4e5"
down_revision: str | None = "l0m1n2o3p4q5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The foreign key locks the projects table. Give up rather than queue every
# later query behind a long reader; the deploy reruns the migration.
_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"

_INDEXES = (
    ("ix_ai_statements_project_hash", ["project_id", "statement_hash"]),
    ("ix_ai_statements_project_subject", ["project_id", "subject"]),
    ("ix_ai_statements_project_batch", ["project_id", "batch_id"]),
)


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.create_table(
        "ai_proposed_statements",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "project_id",
            sa.Uuid(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("branch", sa.String(255), nullable=False),
        sa.Column("action", sa.String(10), nullable=False),
        sa.Column("subject", sa.String(2000), nullable=False),
        sa.Column("predicate", sa.String(2000), nullable=False),
        sa.Column("object_kind", sa.String(10), nullable=False),
        sa.Column("object_value", sa.Text(), nullable=False),
        sa.Column("language", sa.String(35), nullable=True),
        sa.Column("datatype", sa.String(2000), nullable=True),
        sa.Column("statement_hash", sa.String(64), nullable=False),
        sa.Column("source", sa.String(30), nullable=False),
        sa.Column("model", sa.String(255), nullable=True),
        sa.Column("user_id", sa.String(255), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("action IN ('add', 'remove')", name="ck_ai_statements_action"),
    )
    for name, columns in _INDEXES:
        op.create_index(name, "ai_proposed_statements", columns)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for name, _ in reversed(_INDEXES):
        op.drop_index(name, table_name="ai_proposed_statements")
    op.drop_table("ai_proposed_statements")
