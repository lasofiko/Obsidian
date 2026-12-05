"""Публикация полной версии реестра МСП в PostgreSQL и поиск по ней."""

import json
import logging
from collections.abc import Iterator
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from collectors.fns import Company, _normalize_name, _read_database

COMPANY_FIELDS = (
    "inn, kind, name, short_name, ogrn, region_code, region_name, "
    "primary_okved, additional_okved, category_code"
)
logger = logging.getLogger(__name__)


def import_snapshot_to_postgres(path: Path) -> dict:
    """Заменить реестр одной транзакцией. Сбой оставляет последнюю полную версию."""
    with _read_database(path) as source, psycopg.connect(connect_timeout=5) as target:
        row = source.execute("SELECT report FROM snapshot").fetchone()
        if row is None:
            raise ValueError("В SQLite отсутствует отчёт о полном импорте реестра")
        report = json.loads(row[0])
        if report["saved"] < 1:
            raise ValueError("Снимок реестра не содержит записей")

        target.execute("SELECT pg_advisory_xact_lock(223, 1)")
        current = target.execute("SELECT report FROM company_registry_snapshot WHERE singleton").fetchone()
        if current:
            current_report, = current
            if current_report["version"] > report["version"]:
                raise ValueError(f"В PostgreSQL уже есть более свежая версия от {current_report['version']}")
            if (current_report["version"], current_report["sha256"]) == (report["version"], report["sha256"]):
                return {**current_report, "status": "already_loaded"}

        target.execute("DELETE FROM companies")
        rows = source.execute(f"SELECT {COMPANY_FIELDS} FROM companies ORDER BY inn")
        saved = 0
        with target.cursor() as cursor:
            with cursor.copy(f"COPY companies ({COMPANY_FIELDS}, name_key, short_name_key) FROM STDIN") as copy:
                for row in rows:
                    values = list(row)
                    extra_codes = values[8]
                    values[8] = json.loads(extra_codes) if extra_codes else []
                    copy.write_row((*values, _normalize_name(row["name"]), _normalize_name(row["short_name"])))
                    saved += 1
                    if saved % 500_000 == 0:
                        logger.info("PostgreSQL: передано %s/%s записей реестра", saved, report["saved"])

        if saved != report["saved"]:
            raise ValueError(f"Снимок неполный: ожидалось {report['saved']}, прочитано {saved}")
        target.execute("ANALYZE companies")
        target.execute("""
            INSERT INTO company_registry_snapshot (singleton, report) VALUES (true, %s)
            ON CONFLICT (singleton) DO UPDATE SET report = EXCLUDED.report
        """, (Jsonb(report),))
    return {**report, "status": "loaded"}


def _query_companies(where: str, params: list[str]) -> Iterator[Company]:
    with psycopg.connect(connect_timeout=5, row_factory=dict_row) as connection:
        if not connection.execute("SELECT 1 FROM company_registry_snapshot WHERE singleton").fetchone():
            raise RuntimeError("Сначала загрузите реестр МСП командой import-companies")
        with connection.cursor(name="msp_search") as cursor:
            cursor.execute(f"SELECT {COMPANY_FIELDS} FROM companies WHERE {where} ORDER BY inn", params)
            for row in cursor:
                row["additional_okved"] = tuple(row["additional_okved"])
                yield Company(**row)


def lookup_by_inn(inn: str) -> Company | None:
    rows = list(_query_companies("inn = %s", [inn]))
    return rows[0] if rows else None


def lookup_by_name(key: str) -> list[Company]:
    return list(_query_companies("name_key = %s OR short_name_key = %s", [key, key]))


def lookup_by_okved(
    code: str, include_descendants: bool, region_code: str | None, category_code: str | None,
) -> Iterator[Company]:
    if include_descendants:
        pattern = code + ("%" if len(code.rsplit(".", 1)[-1]) == 1 else ".%")
        conditions = ["""(primary_okved = %s OR primary_okved LIKE %s OR EXISTS (
            SELECT 1 FROM unnest(additional_okved) AS activity WHERE activity = %s OR activity LIKE %s
        ))"""]
        params = [code, pattern, code, pattern]
    else:
        conditions = ["(primary_okved = %s OR additional_okved @> ARRAY[%s]::text[])"]
        params = [code, code]
    if region_code is not None:
        conditions.append("region_code = %s")
        params.append(region_code)
    if category_code is not None:
        conditions.append("category_code = %s")
        params.append(category_code)
    yield from _query_companies(" AND ".join(conditions), params)
