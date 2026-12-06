"""История результатов обработки и связи опубликованных сигналов."""
from alembic import op

revision = "0003"
# Both branches shipped 0002. Reconcile the legacy main layout before using the inbox.
down_revision = "0002_main_bridge"


def upgrade():
    op.execute("""
        CREATE TABLE company_events (
            id bigserial PRIMARY KEY, raw_record_id bigint UNIQUE NOT NULL REFERENCES raw_records,
            event_key text, revision bigint NOT NULL, status text NOT NULL,
            candidate jsonb NOT NULL, outcome text NOT NULL
        )
    """)
    op.execute("CREATE INDEX company_events_key ON company_events(event_key,revision)")
    op.execute("""
        CREATE TABLE event_sources (
            event_id text REFERENCES events ON DELETE CASCADE,
            raw_record_id bigint REFERENCES raw_records, evidence text NOT NULL,
            PRIMARY KEY(event_id, raw_record_id)
        )
    """)
    op.execute("""
        CREATE TABLE triggers (
            event_id text REFERENCES events ON DELETE CASCADE, rule_id text NOT NULL,
            payload jsonb NOT NULL, formed_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(event_id,rule_id)
        )
    """)
    op.execute("""
        INSERT INTO triggers SELECT e.event_id,t->>'rule_id',t,e.created_at FROM events e
        CROSS JOIN LATERAL jsonb_array_elements(e.payload->'triggers') t
    """)
    op.execute("""
        CREATE TABLE pipeline_runs (
            id bigserial PRIMARY KEY, started_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz, processed integer NOT NULL DEFAULT 0,
            published integer NOT NULL DEFAULT 0, error text
        )
    """)


def downgrade():
    for table in ("pipeline_runs", "triggers", "event_sources", "company_events"):
        op.drop_table(table)
