"""Record the applied compare snapshot on its pull request."""

from alembic import op
import sqlalchemy as sa

revision = "a2c4e6f8b0d2"
down_revision = "d1e2c3i4s5n6"
branch_labels = None
depends_on = None

# These statements lock existing tables. Give up rather than queue every
# later query behind a long reader; the deploy reruns the migration.
_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.add_column("pull_requests", sa.Column("compare_head_ref", sa.String(255)))
    op.add_column("pull_requests", sa.Column("compare_snapshot", sa.String(64)))
    op.add_column("pull_requests", sa.Column("compare_commit_sha", sa.String(40)))
    op.add_column("pull_requests", sa.Column("compare_applied", sa.Integer()))
    op.create_index(
        "ix_pull_requests_compare_pair",
        "pull_requests",
        ["project_id", "target_branch", "compare_head_ref", "pr_number"],
        postgresql_where=sa.text("compare_head_ref IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.drop_index("ix_pull_requests_compare_pair", table_name="pull_requests")
    op.drop_column("pull_requests", "compare_applied")
    op.drop_column("pull_requests", "compare_commit_sha")
    op.drop_column("pull_requests", "compare_snapshot")
    op.drop_column("pull_requests", "compare_head_ref")
