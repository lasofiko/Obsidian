"""Состояние спорной ревизии и готовность контрольного реестра."""
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade():
    op.execute("""
        ALTER TABLE event_state ADD COLUMN winner_inn text,
                                ADD COLUMN winner_conflict boolean NOT NULL DEFAULT false
    """)
    op.execute("""
        ALTER TABLE notifications DROP CONSTRAINT notifications_event_id_revision_key,
                                ADD UNIQUE (event_id, revision, kind)
    """)
    op.execute("""
        CREATE TABLE control_registry_import (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton)
        )
    """)
    # Sources can replace the protocol text or URL under the same document_id.
    op.execute("ALTER TABLE candidate_results ADD COLUMN document_digest bytea")
    op.execute("UPDATE candidate_results SET document_digest = sha256(convert_to(document::text, 'UTF8'))")
    op.execute("""
        ALTER TABLE candidate_results DROP CONSTRAINT candidate_results_pkey,
            ADD PRIMARY KEY (source_name, document_id, document_digest)
    """)
    # Old workers may already have acknowledged two different winners as repeats.
    # Use the inbox history as well as legacy results (run_once has no raw_record_id).
    op.execute("""
        CREATE TEMP TABLE migration_0006_winners ON COMMIT DROP AS
        WITH reports AS (
            SELECT e.event_id, s.revision, e.payload->>'inn' AS inn, 'published' AS outcome
              FROM events e JOIN event_state s USING (event_id)
            UNION ALL
            SELECT encode(sha256(convert_to(event_key, 'UTF8')), 'hex'), revision,
                   candidate->>'inn', outcome
              FROM company_events WHERE status = 'verified'
            UNION ALL
            SELECT encode(sha256(convert_to(candidate->>'event_key', 'UTF8')), 'hex'),
                   (candidate->>'revision')::bigint, candidate->>'inn', outcome
              FROM candidate_results WHERE candidate->>'status' = 'verified'
        )
        SELECT event_id, revision, array_agg(DISTINCT inn ORDER BY inn) AS inns
          FROM reports JOIN event_state USING (event_id, revision)
         WHERE inn IS NOT NULL AND outcome <> 'stale'
         GROUP BY event_id, revision
        HAVING bool_or(outcome IN ('published', 'updated', 'unchanged', 'no_matching_rule'))
    """)
    op.execute("""
        UPDATE event_state s
           SET winner_inn = CASE WHEN cardinality(w.inns) = 1 THEN w.inns[1] END,
               winner_conflict = cardinality(w.inns) > 1
          FROM migration_0006_winners w WHERE s.event_id = w.event_id
    """)
    op.execute("""
        DELETE FROM events e USING event_state s
         WHERE e.event_id = s.event_id AND s.winner_conflict
    """)
    op.execute("""
        WITH notices AS (
            INSERT INTO notifications (event_id, revision, kind, payload)
            SELECT event_id, revision, 'winner_conflict', jsonb_build_object(
                'reason', 'Документы одной ревизии указывают разные ИНН победителя. Рекомендация снята.',
                'inns', inns)
              FROM migration_0006_winners WHERE cardinality(inns) > 1
            RETURNING id
        )
        SELECT pg_notify('obsidian_events', id::text) FROM notices
    """)


def downgrade():
    # The old uniqueness constraint cannot represent a conflict after publication.
    # PostgreSQL rejects the entire downgrade if such notices already exist.
    op.execute("""
        ALTER TABLE notifications DROP CONSTRAINT notifications_event_id_revision_kind_key,
                                 ADD UNIQUE (event_id, revision)
    """)
    op.execute("""
        ALTER TABLE candidate_results DROP CONSTRAINT candidate_results_pkey,
            ADD PRIMARY KEY (source_name, document_id)
    """)
    op.drop_column("candidate_results", "document_digest")
    op.drop_column("event_state", "winner_conflict")
    op.drop_column("event_state", "winner_inn")
    op.drop_table("control_registry_import")
