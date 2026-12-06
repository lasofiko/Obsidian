"""Keep a diagnostic for recommendations rejected during projection."""
from alembic import op

revision = "0015"
down_revision = "0014"


def upgrade():
    op.execute("""
        CREATE TABLE recommendation_projection_errors (
            event_id text PRIMARY KEY,
            generation bigint NOT NULL,
            reason text NOT NULL,
            failed_at timestamptz NOT NULL DEFAULT now()
        )
    """)


def downgrade():
    op.execute("DROP TABLE recommendation_projection_errors")
