"""Поиск в реестре, пакетное пополнение и атомарная замена полного снимка."""
import logging
from datetime import date
from itertools import islice
from unicodedata import normalize

from psycopg.types.json import Jsonb
from sqlalchemy import text

from backend.database.connection import postgres_engine
from ml.entity_resolver import company_name_key
from shared.contracts import Company

engine = postgres_engine(pool_pre_ping=True)
logger = logging.getLogger(__name__)
REGISTRY_WRITE_LOCK = text("SELECT pg_advisory_xact_lock(223, hashtext(current_schema()))")


def normalized(name):
    return " ".join(normalize("NFKC", name).casefold().split())


def registry_ready():
    with engine.connect() as conn:
        return conn.scalar(text("""
            SELECT EXISTS (SELECT FROM company_registry_snapshot)
                OR EXISTS (SELECT FROM control_registry_import)
        """))


def _refresh_company_count(conn, count=None):
    if conn.scalar(text("SELECT to_regclass('company_registry_totals')")) is not None:
        conn.execute(text("""
            UPDATE company_registry_totals
            SET company_count = COALESCE(CAST(:count AS bigint), (SELECT count(*) FROM companies))
            WHERE singleton
        """), {"count": count})


def import_companies(records, batch_size=1000, *, snapshot=None, control_dataset=False):
    if batch_size < 1:
        raise ValueError("batch_size должен быть положительным")
    if snapshot is not None:
        return _replace_snapshot(records, snapshot)
    records = iter(records)
    with engine.begin() as conn:
        conn.execute(REGISTRY_WRITE_LOCK)
        if control_dataset and conn.scalar(text("SELECT EXISTS (SELECT FROM company_registry_snapshot)")):
            raise ValueError("Контрольные записи нельзя загрузить поверх полного снимка реестра")
        loaded = False
        while batch := list(islice(records, batch_size)):
            loaded = True
            for record in batch:
                company = Company.model_validate(record)
                company.normalized_name = normalized(company.normalized_name or company.name)
                row = conn.execute(text("""
                    INSERT INTO companies (inn, normalized_name, match_key, region, as_of, payload)
                    VALUES (:inn, :name, :match_key, :region, :as_of, CAST(:payload AS jsonb))
                    ON CONFLICT (inn) DO UPDATE SET normalized_name=excluded.normalized_name,
                        match_key=excluded.match_key, region=excluded.region, as_of=excluded.as_of, payload=excluded.payload
                    WHERE companies.as_of <= excluded.as_of RETURNING inn
                """), dict(inn=company.inn, name=company.normalized_name, region=company.region,
                           match_key=company_name_key(company.name), as_of=company.as_of, payload=company.model_dump_json())).first()
                if row is None:
                    continue
                conn.execute(text("DELETE FROM company_okveds WHERE inn=:inn"), {"inn": company.inn})
                codes = set(company.additional_okveds)
                if company.main_okved:
                    codes.add(company.main_okved)
                if codes:
                    conn.execute(text("INSERT INTO company_okveds VALUES (:inn,:code,:main)"),
                                 [dict(inn=company.inn, code=c, main=c == company.main_okved) for c in codes])
        if control_dataset and loaded:
            conn.execute(text("INSERT INTO control_registry_import DEFAULT VALUES ON CONFLICT DO NOTHING"))
        if loaded:
            _refresh_company_count(conn)


def _replace_snapshot(records, report):
    version = date.fromisoformat(report["version"])
    expected_count = report["saved"]
    if expected_count < 1:
        raise ValueError("Снимок реестра пуст")
    with engine.begin() as conn:
        conn.execute(REGISTRY_WRITE_LOCK)
        current = conn.scalar(text("SELECT report FROM company_registry_snapshot WHERE singleton"))
        if current:
            if current["version"] > report["version"]:
                raise ValueError(f"В PostgreSQL уже есть более свежий снимок от {current['version']}")
            if (current["version"], current["sha256"]) == (report["version"], report["sha256"]):
                return {**current, "status": "already_loaded"}

        conn.execute(text("DELETE FROM companies"))
        saved = 0
        with conn.connection.driver_connection.cursor() as cursor:
            with cursor.copy("COPY companies (inn, normalized_name, match_key, region, as_of, payload) FROM STDIN") as bulk:
                for record in records:
                    company = Company.model_validate(record)
                    if company.as_of != version:
                        raise ValueError(f"Дата записи {company.inn} отличается от даты снимка")
                    company.normalized_name = normalized(company.normalized_name or company.name)
                    bulk.write_row((company.inn, company.normalized_name, company_name_key(company.name),
                                    company.region, version, company.model_dump_json()))
                    saved += 1
                    if saved % 500_000 == 0:
                        logger.info("PostgreSQL: передано %s/%s записей реестра", saved, expected_count)
            if saved != expected_count:
                raise ValueError(f"Снимок неполный: ожидалось {expected_count}, прочитано {saved}")
            logger.info("Заполняем справочник ОКВЭД")
            cursor.execute("""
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
            cursor.execute("ANALYZE companies")
            cursor.execute("ANALYZE company_okveds")
            cursor.execute("""
                INSERT INTO company_registry_snapshot (singleton, report) VALUES (true, %s)
                ON CONFLICT (singleton) DO UPDATE SET report = EXCLUDED.report
            """, (Jsonb(report),))
        _refresh_company_count(conn, saved)
    return {**report, "status": "loaded"}


def _search(**filters):
    clauses = {"inn": "inn=:inn", "name": "normalized_name=:name", "region": "region=:region",
               "match_key": "match_key=:match_key",
               "okved": "inn IN (SELECT inn FROM company_okveds WHERE okved=:okved)"}
    conditions = [clauses[key] for key, value in filters.items() if value is not None]
    query = "SELECT payload FROM companies WHERE " + " AND ".join(conditions) + " ORDER BY inn"
    with engine.connect() as conn:
        return [Company.model_validate(row) for row in conn.execute(text(query), filters).scalars()]


def get_company_by_inn(inn):
    rows = _search(inn=inn)
    return rows[0] if rows else None


def find_companies_by_name(name, region=None):
    return get_company_candidates(name, region)


def get_company_candidates(name, region=None, okved=None):
    return _search(name=normalized(name), region=region, okved=okved)


def find_companies_by_okved(okved):
    return _search(okved=okved)


def companies_by_match_key(key):
    return _search(match_key=key)
