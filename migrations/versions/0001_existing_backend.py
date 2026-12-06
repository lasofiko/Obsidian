"""Adopt the existing FactScope schema, including pre-Alembic volumes."""
from alembic import op

revision = "0001"
down_revision = None


def upgrade():
    op.execute("""
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (payload ? 'event_id' AND payload->>'event_id' = event_id)
)
""")
    op.execute("""
CREATE TABLE IF NOT EXISTS event_state (
    event_id TEXT PRIMARY KEY,
    revision BIGINT NOT NULL DEFAULT 0
)
""")
    op.execute("""
CREATE TABLE IF NOT EXISTS candidate_results (
    source_name TEXT NOT NULL,
    document_id TEXT NOT NULL,
    document JSONB NOT NULL,
    candidate JSONB NOT NULL,
    outcome TEXT NOT NULL,
    processed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source_name, document_id)
)
""")
    op.execute("""
CREATE TABLE IF NOT EXISTS notifications (
    id BIGSERIAL PRIMARY KEY,
    event_id TEXT NOT NULL,
    revision BIGINT NOT NULL,
    kind TEXT NOT NULL,
    payload JSONB NOT NULL,
    UNIQUE (event_id, revision)
)
""")


def downgrade():
    raise RuntimeError("Базовая ревизия включает существующие данные и не поддерживает откат")
