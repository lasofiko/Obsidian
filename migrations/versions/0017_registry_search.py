"""Index public registry lookups and store the exact count from registry imports."""

from alembic import op

revision = "0017"
down_revision = "0016"


def upgrade():
    op.create_index("companies_region_inn", "companies", ["region", "inn"])
    op.execute("""
        DO $$
        DECLARE extension_schema text;
        BEGIN
            IF NOT EXISTS (SELECT FROM pg_available_extensions WHERE name = 'pg_trgm') THEN
                RETURN;
            END IF;
            IF NOT EXISTS (SELECT FROM pg_extension WHERE extname = 'pg_trgm') THEN
                PERFORM pg_advisory_xact_lock(6247982, 1);
                CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;
            END IF;
            SELECT n.nspname INTO STRICT extension_schema FROM pg_extension e
            JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = 'pg_trgm';
            EXECUTE format(
                'CREATE INDEX companies_search_trgm ON companies USING gin '
                '((lower(payload->>''name'')) %I.gin_trgm_ops, inn %I.gin_trgm_ops)',
                extension_schema, extension_schema
            );
        END
        $$
    """)
    op.execute("""
        CREATE TABLE company_registry_totals (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            company_count bigint CHECK (company_count >= 0)
        )
    """)
    # Plan the expensive fallback only when a direct write invalidates the count.
    op.execute("""
        CREATE FUNCTION registered_company_count() RETURNS bigint
        LANGUAGE plpgsql STABLE SET search_path FROM CURRENT AS $$
        DECLARE total bigint;
        BEGIN
            SELECT company_count INTO total FROM company_registry_totals WHERE singleton;
            IF total IS NULL THEN
                SELECT count(*) INTO total FROM companies;
            END IF;
            RETURN total;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION invalidate_company_registry_total() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            EXECUTE format(
                'UPDATE %I.company_registry_totals SET company_count = NULL WHERE singleton',
                TG_TABLE_SCHEMA
            );
            RETURN NULL;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER companies_invalidate_total
        AFTER INSERT OR DELETE OR TRUNCATE ON companies
        FOR EACH STATEMENT EXECUTE FUNCTION invalidate_company_registry_total()
    """)
    op.execute("INSERT INTO company_registry_totals (company_count) SELECT count(*) FROM companies")


def downgrade():
    op.execute("DROP TRIGGER companies_invalidate_total ON companies")
    op.execute("DROP FUNCTION invalidate_company_registry_total()")
    op.execute("DROP FUNCTION registered_company_count()")
    op.drop_table("company_registry_totals")
    op.execute("DROP INDEX IF EXISTS companies_search_trgm")
    op.drop_index("companies_region_inn", table_name="companies")
