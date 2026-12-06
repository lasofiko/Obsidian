"""Incremental recommendation projection and manager-owned preferences/actions."""
from alembic import op

revision = "0013"
down_revision = "0012"


def upgrade():
    # Send each DDL statement separately so prepared execution can apply it.
    schema = """
        CREATE SEQUENCE recommendation_change_id;
        CREATE TABLE recommendation_dirty (
            event_id text PRIMARY KEY,
            generation bigint NOT NULL DEFAULT nextval('recommendation_change_id')
        );
        CREATE INDEX recommendation_dirty_order ON recommendation_dirty(generation);
        CREATE TABLE recommendation_projection_state (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            policy_version text NOT NULL,
            revision bigint NOT NULL DEFAULT 0
        );
        CREATE TABLE recommendation_events (
            event_id text PRIMARY KEY,
            inn text NOT NULL,
            event_date date,
            detected_at timestamptz NOT NULL,
            formed_at timestamptz NOT NULL DEFAULT now(),
            valid_until date,
            deadline date,
            amount numeric,
            freshness_days integer NOT NULL,
            product_score integer NOT NULL,
            significance integer NOT NULL,
            confidence integer,
            potential integer,
            needs_review boolean NOT NULL,
            summary jsonb NOT NULL,
            evidence jsonb NOT NULL
        );
        CREATE INDEX recommendation_events_inn ON recommendation_events(inn);
        CREATE INDEX recommendation_event_source_raw ON event_sources(raw_record_id);
        CREATE INDEX recommendation_risk_inn ON events ((payload->>'inn'));
        CREATE TABLE recommendation_managers (
            id uuid PRIMARY KEY,
            name text NOT NULL,
            token_hash text NOT NULL UNIQUE,
            preferences jsonb NOT NULL DEFAULT '{}'::jsonb,
            last_login_at timestamptz,
            previous_login_at timestamptz,
            ranking_revision bigint NOT NULL DEFAULT 0,
            active boolean NOT NULL DEFAULT true
        );
        CREATE TABLE recommendation_company_status (
            manager_id uuid NOT NULL REFERENCES recommendation_managers ON DELETE CASCADE,
            inn text NOT NULL,
            favorite boolean NOT NULL DEFAULT false,
            working boolean NOT NULL DEFAULT false,
            PRIMARY KEY (manager_id, inn)
        );
        CREATE TABLE recommendation_actions (
            manager_id uuid NOT NULL REFERENCES recommendation_managers ON DELETE CASCADE,
            event_id text NOT NULL,
            inn text NOT NULL,
            action text NOT NULL CHECK (action IN
                ('shown','opened','source','favorite','working','relevant','irrelevant','hidden')),
            reason text,
            features jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (manager_id, event_id, inn, action)
        );
        CREATE INDEX recommendation_actions_company ON recommendation_actions(manager_id, inn, action);
    """
    for statement in schema.split(";"):
        if statement.strip():
            op.execute(statement)
    op.execute("""
        CREATE FUNCTION queue_recommendation_event() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO recommendation_dirty (event_id)
            VALUES (CASE WHEN TG_OP = 'DELETE' THEN OLD.event_id ELSE NEW.event_id END)
            ON CONFLICT (event_id) DO UPDATE SET generation = EXCLUDED.generation;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER recommendation_event_changed AFTER INSERT OR UPDATE OR DELETE ON events
            FOR EACH ROW EXECUTE FUNCTION queue_recommendation_event();
    """)
    op.execute("""
        CREATE TRIGGER recommendation_source_changed AFTER INSERT OR UPDATE OR DELETE ON event_sources
            FOR EACH ROW EXECUTE FUNCTION queue_recommendation_event();
    """)
    op.execute("""
        CREATE FUNCTION queue_recommendation_proof() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO recommendation_dirty (event_id)
            SELECT event_id FROM event_sources WHERE raw_record_id = NEW.raw_record_id
            ON CONFLICT (event_id) DO UPDATE SET generation = EXCLUDED.generation;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER recommendation_proof_changed AFTER UPDATE OF candidate,status,event_key ON company_events
            FOR EACH ROW WHEN (OLD.candidate IS DISTINCT FROM NEW.candidate OR OLD.status IS DISTINCT FROM NEW.status
                OR OLD.event_key IS DISTINCT FROM NEW.event_key) EXECUTE FUNCTION queue_recommendation_proof();
    """)
    op.execute("""
        INSERT INTO recommendation_dirty (event_id) SELECT event_id FROM events;
    """)


def downgrade():
    schema = """
        DROP TRIGGER recommendation_proof_changed ON company_events;
        DROP FUNCTION queue_recommendation_proof();
        DROP TRIGGER recommendation_source_changed ON event_sources;
        DROP TRIGGER recommendation_event_changed ON events;
        DROP FUNCTION queue_recommendation_event();
        DROP INDEX recommendation_risk_inn;
        DROP INDEX recommendation_event_source_raw;
        DROP TABLE recommendation_actions, recommendation_company_status, recommendation_managers,
            recommendation_events, recommendation_projection_state, recommendation_dirty;
        DROP SEQUENCE recommendation_change_id;
    """
    for statement in schema.split(";"):
        if statement.strip():
            op.execute(statement)
