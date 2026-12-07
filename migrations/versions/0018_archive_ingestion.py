"""Checkpoint archive input and index original articles by their byte offsets."""
from alembic import op

revision = "0018"
down_revision = "0017"


def upgrade():
    op.execute("""
        CREATE TABLE archive_input_cursor (
            scope text NOT NULL, stream text NOT NULL, device bigint NOT NULL, inode bigint NOT NULL,
            file_size bigint NOT NULL, modified_ns bigint NOT NULL, byte_offset bigint NOT NULL,
            line_number bigint NOT NULL, anchor bytea NOT NULL, PRIMARY KEY(scope, stream)
        )
    """)
    op.execute("""
        CREATE TABLE archive_news_articles (
            scope text NOT NULL, document_id text NOT NULL, byte_offset bigint NOT NULL,
            source_name text NOT NULL, source_url text NOT NULL, PRIMARY KEY(scope, document_id)
        )
    """)
    op.execute("""
        CREATE TABLE archive_news_results (
            id bigserial UNIQUE NOT NULL, scope text NOT NULL, digest text NOT NULL, document_id text NOT NULL, source_name text NOT NULL,
            source_url text NOT NULL, payload jsonb NOT NULL, ready boolean NOT NULL DEFAULT false,
            PRIMARY KEY(scope, digest)
        )
    """)
    op.execute("CREATE INDEX archive_news_result_document ON archive_news_results(scope, document_id)")
    op.execute("CREATE INDEX archive_news_result_ready ON archive_news_results(scope, id) WHERE ready")
    op.execute("""
        CREATE INDEX raw_ready_age ON raw_records(enqueued_at)
        WHERE processed_at IS NULL AND dead_lettered_at IS NULL
    """)
    op.execute("CREATE INDEX raw_dead_letters ON raw_records(id) WHERE dead_lettered_at IS NOT NULL")
    op.execute("""
        CREATE INDEX successful_pipeline_runs ON pipeline_runs(finished_at DESC)
        WHERE finished_at IS NOT NULL AND error IS NULL AND NOT waiting_for_registry
    """)


def downgrade():
    op.drop_index("successful_pipeline_runs", table_name="pipeline_runs")
    op.drop_index("raw_dead_letters", table_name="raw_records")
    op.drop_index("raw_ready_age", table_name="raw_records")
    op.drop_table("archive_news_results")
    op.drop_table("archive_news_articles")
    op.drop_table("archive_input_cursor")
