"""Persist administrator decisions and protect manually resolved revisions."""
from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade():
    op.execute("ALTER TABLE recommendation_managers ADD COLUMN can_moderate boolean NOT NULL DEFAULT false")
    op.execute("ALTER TABLE event_state ADD COLUMN manually_resolved boolean NOT NULL DEFAULT false")
    op.execute("""
        CREATE TABLE admin_reviews (
            id uuid PRIMARY KEY,
            actor_id uuid NOT NULL REFERENCES recommendation_managers(id),
            actor_name text NOT NULL,
            target text NOT NULL,
            revision bigint,
            title text NOT NULL,
            action text NOT NULL CHECK (action IN ('approve', 'reject', 'hold', 'withdraw', 'keep')),
            comment text NOT NULL,
            outcome text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("CREATE INDEX admin_reviews_target ON admin_reviews(target, revision, created_at DESC)")
    op.execute("CREATE INDEX admin_reviews_recent ON admin_reviews(created_at DESC, id DESC)")
    op.execute("CREATE INDEX candidate_results_digest ON candidate_results(document_digest)")


def downgrade():
    op.drop_index("candidate_results_digest", table_name="candidate_results")
    op.drop_table("admin_reviews")
    op.drop_column("event_state", "manually_resolved")
    op.drop_column("recommendation_managers", "can_moderate")
