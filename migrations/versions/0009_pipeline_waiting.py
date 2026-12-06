"""Distinguish a completed empty run from one waiting for the first registry import."""
from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade():
    op.execute("ALTER TABLE pipeline_runs ADD COLUMN waiting_for_registry boolean NOT NULL DEFAULT false")


def downgrade():
    op.drop_column("pipeline_runs", "waiting_for_registry")
