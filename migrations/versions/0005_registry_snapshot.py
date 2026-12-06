"""Версия полного снимка МСП в PostgreSQL."""

from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade():
    # The legacy main 0002 already created this table with the same schema.
    op.execute("""
        CREATE TABLE IF NOT EXISTS company_registry_snapshot (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            report jsonb NOT NULL
        )
    """)


def downgrade():
    op.drop_table("company_registry_snapshot")
