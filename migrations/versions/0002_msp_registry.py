"""Хранение полного снимка реестра МСП."""

from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.execute("""
        CREATE TABLE companies (
            inn text PRIMARY KEY CHECK (inn ~ '^([0-9]{10}|[0-9]{12})$'),
            kind text NOT NULL CHECK (kind IN ('organization', 'entrepreneur')),
            name text,
            short_name text,
            ogrn text,
            region_code text,
            region_name text,
            primary_okved text,
            additional_okved text[] NOT NULL,
            category_code text,
            name_key text,
            short_name_key text
        )
    """)
    op.execute("CREATE INDEX companies_name_key_idx ON companies (name_key) WHERE name_key IS NOT NULL")
    op.execute("CREATE INDEX companies_short_name_key_idx ON companies (short_name_key) WHERE short_name_key IS NOT NULL")
    op.execute("CREATE INDEX companies_primary_okved_idx ON companies (primary_okved)")
    op.execute("CREATE INDEX companies_additional_okved_idx ON companies USING gin (additional_okved)")
    op.execute("""
        CREATE TABLE company_registry_snapshot (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            report jsonb NOT NULL
        )
    """)


def downgrade():
    op.execute("DROP TABLE company_registry_snapshot")
    op.execute("DROP TABLE companies")
