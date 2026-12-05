"""Track committed changes to the provenance and decision ledgers."""

import sqlalchemy as sa
from alembic import op

revision = "b3d5f7a9c1e3"
down_revision = "a2c4e6f8b0d2"
branch_labels = None
depends_on = None

_LEDGERS = (
    "ai_proposed_statements",
    "translation_records",
    "llm_generated_entities",
    "compare_decisions",
)
_EVENTS = {
    "insert": "NEW TABLE AS affected",
    "update": "OLD TABLE AS previous NEW TABLE AS affected",
    "delete": "OLD TABLE AS affected",
    "truncate": "",
}

# These statements lock existing tables. Give up rather than queue every
# later query behind a long reader; the deploy reruns the migration.
_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.create_table(
        "compare_ledger_revisions",
        sa.Column(
            "project_id",
            sa.Uuid(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("generation", sa.BigInteger(), nullable=False),
    )
    op.execute("""
        CREATE FUNCTION bump_compare_ledger_revision() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'TRUNCATE' THEN
                UPDATE compare_ledger_revisions SET generation = generation + 1;
            ELSIF TG_OP = 'UPDATE' THEN
                INSERT INTO compare_ledger_revisions (project_id, generation)
                SELECT projects.id, 1
                FROM projects
                JOIN (
                    SELECT project_id FROM affected
                    UNION
                    SELECT project_id FROM previous
                ) AS changed ON projects.id = changed.project_id
                ORDER BY projects.id
                ON CONFLICT (project_id) DO UPDATE
                    SET generation = compare_ledger_revisions.generation + 1;
            ELSE
                INSERT INTO compare_ledger_revisions (project_id, generation)
                SELECT DISTINCT projects.id, 1
                FROM projects JOIN affected ON projects.id = affected.project_id
                ORDER BY projects.id
                ON CONFLICT (project_id) DO UPDATE
                    SET generation = compare_ledger_revisions.generation + 1;
            END IF;
            RETURN NULL;
        END;
        $$;
    """)
    # Statement triggers coalesce a bulk ledger write into one bump per
    # project. Joining projects also handles ledger deletes via FK cascade.
    for table in _LEDGERS:
        for event, transition in _EVENTS.items():
            referencing = f"REFERENCING {transition}" if transition else ""
            op.execute(
                f"CREATE TRIGGER compare_revision_{event} AFTER {event} ON {table} "
                f"{referencing} FOR EACH STATEMENT EXECUTE FUNCTION bump_compare_ledger_revision()"
            )


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for table in _LEDGERS:
        for event in _EVENTS:
            op.execute(f"DROP TRIGGER compare_revision_{event} ON {table}")
    op.execute("DROP FUNCTION bump_compare_ledger_revision()")
    op.drop_table("compare_ledger_revisions")
