"""Store queue attempts and source job health without rewriting existing payloads."""
from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade():
    op.execute("""
        ALTER TABLE raw_records
            ADD COLUMN enqueued_at timestamptz NOT NULL DEFAULT now(),
            ADD COLUMN processing_attempts integer NOT NULL DEFAULT 0 CHECK (processing_attempts >= 0),
            ADD COLUMN processing_failures bigint NOT NULL DEFAULT 0,
            ADD COLUMN processing_run_id bigint,
            ADD COLUMN processing_started_at timestamptz,
            ADD COLUMN next_attempt_at timestamptz,
            ADD COLUMN dead_lettered_at timestamptz,
            ADD COLUMN last_processing_error text
    """)
    op.execute("""
        CREATE INDEX runnable_raw_records ON raw_records(id)
        WHERE processed_at IS NULL AND dead_lettered_at IS NULL
    """)
    op.execute("""
        CREATE INDEX interrupted_raw_records ON raw_records(id)
        WHERE processed_at IS NULL AND processing_started_at IS NOT NULL
    """)
    op.execute("ALTER TABLE pipeline_runs ADD COLUMN last_progress_at timestamptz NOT NULL DEFAULT now()")
    op.execute("""
        CREATE TABLE processing_cooldowns (
            dependency text PRIMARY KEY, retry_at timestamptz NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE source_job_health (
            job_id text PRIMARY KEY,
            enabled boolean NOT NULL DEFAULT true,
            interval_seconds integer NOT NULL CHECK (interval_seconds > 0),
            last_started_at timestamptz,
            last_finished_at timestamptz,
            last_success_at timestamptz,
            errors bigint NOT NULL DEFAULT 0,
            successes bigint NOT NULL DEFAULT 0,
            last_error text
        )
    """)


def downgrade():
    op.drop_table("source_job_health")
    op.drop_table("processing_cooldowns")
    op.drop_column("pipeline_runs", "last_progress_at")
    op.drop_index("interrupted_raw_records", table_name="raw_records")
    op.drop_index("runnable_raw_records", table_name="raw_records")
    op.execute("""
        ALTER TABLE raw_records DROP COLUMN last_processing_error, DROP COLUMN dead_lettered_at,
            DROP COLUMN next_attempt_at, DROP COLUMN processing_started_at, DROP COLUMN processing_run_id,
            DROP COLUMN processing_attempts, DROP COLUMN processing_failures, DROP COLUMN enqueued_at
    """)
