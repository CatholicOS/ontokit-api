"""Add per-change compare decisions.

Revision ID: d1e2c3i4s5n6
Revises: c0m1p2a3r4e5
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d1e2c3i4s5n6"
down_revision: str | None = "c0m1p2a3r4e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The foreign key locks the projects table. Give up rather than queue every
# later query behind a long reader; the deploy reruns the migration.
_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.create_table(
        "compare_decisions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "project_id",
            sa.Uuid(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("base_ref", sa.String(255), nullable=False),
        sa.Column("head_ref", sa.String(255), nullable=False),
        sa.Column("change_id", sa.String(32), nullable=False),
        sa.Column("decision", sa.String(10), nullable=False),
        sa.Column("edited_value", sa.JSON(), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("base_sha", sa.String(64), nullable=False),
        sa.Column("head_sha", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(255), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "project_id", "base_ref", "head_ref", "change_id", name="uq_compare_decisions_change"
        ),
        sa.CheckConstraint(
            "decision IN ('accepted', 'rejected', 'pending')", name="ck_compare_decisions_decision"
        ),
    )


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.drop_table("compare_decisions")
