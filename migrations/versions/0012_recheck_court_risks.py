"""Requeue previously verified court acts which never had a publication rule."""
from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade():
    # A decision already published, withdrawn, disputed or superseded keeps its
    # revision. Only a diagnostic-only decision can enter publication for the first time.
    op.execute("""
        WITH eligible AS (
            SELECT ce.raw_record_id, es.event_id
            FROM company_events ce JOIN event_state es
              ON es.event_id = encode(sha256(convert_to(ce.event_key, 'UTF8')), 'hex')
             AND es.revision = ce.revision AND es.winner_inn = ce.candidate->>'inn'
            WHERE ce.status = 'verified' AND ce.outcome IN ('no_matching_rule','already_processed')
              AND ce.candidate->>'event_type' = 'court_enforcement'
              AND NOT es.winner_conflict
              AND NOT EXISTS (SELECT FROM events WHERE event_id = es.event_id)
              AND NOT EXISTS (SELECT FROM notifications WHERE event_id = es.event_id)
        ), reset_unpublished AS (
            UPDATE event_state SET revision=0, winner_inn=NULL
            WHERE event_id IN (SELECT event_id FROM eligible) RETURNING event_id
        )
        UPDATE raw_records SET processed_at=NULL WHERE id IN (
            SELECT raw_record_id FROM eligible JOIN reset_unpublished USING(event_id)
        )
    """)


def downgrade():
    # Published events and the audit history survive a schema rollback.
    pass
