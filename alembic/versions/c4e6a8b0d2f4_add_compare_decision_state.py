"""Track dependency fingerprints and explicit compare proposal replacements."""

import sqlalchemy as sa
from alembic import op

revision = "c4e6a8b0d2f4"
down_revision = "b3d5f7a9c1e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "compare_decisions", sa.Column("dependency_fingerprint", sa.JSON(), nullable=True)
    )
    op.add_column("compare_decisions", sa.Column("superseded_by", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("compare_decisions", "superseded_by")
    op.drop_column("compare_decisions", "dependency_fingerprint")
