"""Separate informational demo material from verified banking signals."""
from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade():
    op.execute("""
        CREATE TABLE demo_materials (
            kind text NOT NULL CHECK (kind IN ('news', 'vacancy')),
            document_id text NOT NULL,
            payload jsonb NOT NULL,
            PRIMARY KEY (kind, document_id)
        )
    """)


def downgrade():
    op.drop_table("demo_materials")
