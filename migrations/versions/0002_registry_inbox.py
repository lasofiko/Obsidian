"""Реестр компаний и очередь исходных документов."""
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.execute("""
        CREATE TABLE companies (
            inn text PRIMARY KEY CHECK (inn ~ '^([0-9]{10}|[0-9]{12})$'),
            normalized_name text NOT NULL, region text, as_of date NOT NULL,
            payload jsonb NOT NULL
        )
    """)
    op.execute("CREATE INDEX companies_name_region ON companies(normalized_name, region)")
    op.execute("""
        CREATE TABLE company_okveds (
            inn text REFERENCES companies ON DELETE CASCADE,
            okved text NOT NULL, is_main boolean NOT NULL,
            PRIMARY KEY (inn, okved)
        )
    """)
    op.execute("CREATE INDEX companies_by_okved ON company_okveds(okved, inn)")
    op.execute("""
        CREATE TABLE raw_records (
            id bigserial PRIMARY KEY, source text NOT NULL, source_record_id text NOT NULL,
            digest text NOT NULL, payload jsonb NOT NULL, processed_at timestamptz,
            UNIQUE(source, source_record_id, digest)
        )
    """)
    op.execute("CREATE INDEX pending_raw_records ON raw_records(id) WHERE processed_at IS NULL")


def downgrade():
    op.drop_table("raw_records")
    op.drop_table("company_okveds")
    op.drop_table("companies")
