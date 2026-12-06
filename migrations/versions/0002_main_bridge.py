"""Reconcile the incompatible registry layout published as 0002 on main."""

from importlib import import_module
from unicodedata import normalize

from alembic import op
from psycopg.types.json import Jsonb
from sqlalchemy import inspect

revision = "0002_main_bridge"
down_revision = "0002"

LEGACY_COLUMNS = {
    "inn", "kind", "name", "short_name", "ogrn", "region_code", "region_name",
    "primary_okved", "additional_okved", "category_code",
}
CANONICAL_COLUMNS = {"inn", "normalized_name", "region", "as_of", "payload"}
BATCH_SIZE = 10_000


def _company(row, as_of):
    full_name = (row.name or "").strip()
    short_name = (row.short_name or "").strip()
    name = short_name or full_name or row.inn
    registration_number = (row.ogrn or "").strip() or None
    region = (row.region_name or "").strip() or (row.region_code or "").strip() or None
    company = {
        "inn": row.inn,
        "name": name,
        "full_name": full_name or None,
        "short_name": short_name or None,
        "normalized_name": " ".join(normalize("NFKC", name).casefold().split()),
        "region": region,
        "region_name": row.region_name,
        "region_code": row.region_code,
        "kind": row.kind,
        "ogrn": registration_number if row.kind == "organization" else None,
        "ogrnip": registration_number if row.kind == "entrepreneur" else None,
        "main_okved": (row.primary_okved or "").strip() or None,
        "additional_okveds": [code.strip() for code in row.additional_okved if code and code.strip()],
        "category": (row.category_code or "").strip() or None,
        "as_of": as_of.isoformat(),
    }
    return row.inn, company["normalized_name"], company["region"], as_of, Jsonb(company)


def upgrade():
    # Offline SQL is generated for the canonical schema, so no database to inspect.
    if op.get_context().as_sql:
        return
    conn = op.get_bind()
    inspector = inspect(conn)
    schema = conn.exec_driver_sql("SELECT current_schema()").scalar_one()
    columns = {column["name"] for column in inspector.get_columns("companies", schema=schema)}
    if CANONICAL_COLUMNS <= columns:
        return
    if not LEGACY_COLUMNS <= columns:
        raise RuntimeError("Неизвестная схема реестра МСП для ревизии 0002")

    as_of = conn.exec_driver_sql("""
        SELECT (report->>'version')::date FROM company_registry_snapshot WHERE singleton
    """).scalar_one_or_none()
    if as_of is None and conn.exec_driver_sql("SELECT EXISTS (SELECT FROM companies)").scalar_one():
        raise RuntimeError("Для переноса реестра из main нужна дата сохранённого снимка МСП")

    op.rename_table("companies", "main_0002_companies")
    op.execute("ALTER TABLE main_0002_companies RENAME CONSTRAINT companies_pkey TO main_0002_companies_pkey")
    # Use the same DDL as a fresh dev installation for companies, OKVED and the inbox.
    import_module("migrations.versions.0002_registry_inbox").upgrade()

    after = ""
    with conn.connection.driver_connection.cursor() as cursor:
        while rows := conn.exec_driver_sql("""
            SELECT inn, kind, name, short_name, ogrn, region_code, region_name,
                   primary_okved, additional_okved, category_code
            FROM main_0002_companies WHERE inn > %s ORDER BY inn LIMIT %s
        """, (after, BATCH_SIZE)).all():
            with cursor.copy("COPY companies (inn, normalized_name, region, as_of, payload) FROM STDIN") as bulk:
                for row in rows:
                    bulk.write_row(_company(row, as_of))
            after = rows[-1].inn

    op.execute("""
        INSERT INTO company_okveds (inn, okved, is_main)
        SELECT c.inn, code.okved, code.okved = COALESCE(c.payload->>'main_okved', '')
        FROM companies c
        CROSS JOIN LATERAL (
            SELECT c.payload->>'main_okved' AS okved
            UNION
            SELECT jsonb_array_elements_text(c.payload->'additional_okveds')
        ) code
        WHERE code.okved IS NOT NULL
    """)
    op.drop_table("main_0002_companies")


def downgrade():
    # 0002 on this branch means the canonical inbox layout.
    pass
