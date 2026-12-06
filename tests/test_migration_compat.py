import json
import warnings
from datetime import date
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text

from backend.repositories import registry
from ml.entity_resolver import company_name_key
from shared.contracts import Company
from pydantic import ValidationError
from test_backend import isolated_db


def test_migration_graph_has_one_registry_revision():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    with warnings.catch_warnings():
        warnings.filterwarnings("error", message=r"Revision .* is present more than once")
        assert scripts.get_current_head() is not None
        assert Path(scripts.get_revision("0002").path).name == "0002_registry_inbox.py"
        assert scripts.get_revision("0002_main_bridge").down_revision == "0002"


@pytest.mark.parametrize("name, short_name, expected_name, expected_full, expected_short", [
    (None, "  ", "4028045591", None, None),
    (" \t", "", "4028045591", None, None),
    (" ООО Пример ", " ООО П ", "ООО П", "ООО Пример", "ООО П"),
])
def test_bridge_normalizes_optional_company_names(name, short_name, expected_name, expected_full, expected_short):
    bridge = import_module("migrations.versions.0002_main_bridge")
    row = SimpleNamespace(inn="4028045591", kind="organization", name=name, short_name=short_name,
                          ogrn=None, region_name=None, region_code=None, primary_okved=None,
                          additional_okved=[], category_code=None)
    *_, payload = bridge._company(row, date(2026, 11, 10))
    assert (payload.obj["name"], payload.obj["full_name"], payload.obj["short_name"]) == (
        expected_name, expected_full, expected_short)
    Company.model_validate(payload.obj)


@pytest.mark.parametrize("missing_name", [None, "", " \t\n"])
def test_already_migrated_company_accepts_missing_optional_names(missing_name):
    company = Company(inn="4028045591", name="4028045591", as_of="2026-11-10",
                      full_name=missing_name, short_name=missing_name)
    assert company.full_name is None and company.short_name is None


def test_required_company_name_is_still_validated():
    with pytest.raises(ValidationError):
        Company(inn="4028045591", name="  ", as_of="2026-11-10")


@pytest.mark.parametrize("isolated_db", ["0001"], indirect=True)
@pytest.mark.parametrize("load_snapshot", [False, True])
def test_upgrade_from_main_0002(isolated_db, load_snapshot):
    report = {"version": "2026-11-10", "saved": 3, "sha256": "test-checksum", "archive": "test.zip"}
    legacy_event = {"event_id": "legacy-event", "triggers": [{"rule_id": "tender_winner_credit"}]}
    with registry.engine.begin() as conn:
        # main d69ac3f created a different schema and used the same revision ID.
        conn.exec_driver_sql("""
            CREATE TABLE companies (
                inn text PRIMARY KEY CHECK (inn ~ '^([0-9]{10}|[0-9]{12})$'),
                kind text NOT NULL CHECK (kind IN ('organization', 'entrepreneur')),
                name text, short_name text, ogrn text, region_code text, region_name text,
                primary_okved text, additional_okved text[] NOT NULL,
                category_code text, name_key text, short_name_key text
            )
        """)
        conn.exec_driver_sql("CREATE INDEX companies_name_key_idx ON companies (name_key) WHERE name_key IS NOT NULL")
        conn.exec_driver_sql("CREATE INDEX companies_short_name_key_idx ON companies (short_name_key) WHERE short_name_key IS NOT NULL")
        conn.exec_driver_sql("CREATE INDEX companies_primary_okved_idx ON companies (primary_okved)")
        conn.exec_driver_sql("CREATE INDEX companies_additional_okved_idx ON companies USING gin (additional_okved)")
        conn.exec_driver_sql("""
            CREATE TABLE company_registry_snapshot (
                singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton), report jsonb NOT NULL
            )
        """)
        conn.exec_driver_sql("UPDATE alembic_version SET version_num='0002'")
        conn.execute(text("INSERT INTO events(event_id,payload) VALUES (:id, CAST(:payload AS jsonb))"),
                     {"id": legacy_event["event_id"], "payload": json.dumps(legacy_event)})
        if load_snapshot:
            conn.execute(text("INSERT INTO company_registry_snapshot (report) VALUES (CAST(:report AS jsonb))"),
                         {"report": json.dumps(report)})
            conn.exec_driver_sql("""
                INSERT INTO companies (inn, kind, name, short_name, ogrn, region_code, region_name,
                                       primary_okved, additional_okved, category_code)
                VALUES ('6163219921', 'organization', 'Общество с ограниченной ответственностью Регион-Юг',
                        'ООО «РЕГИОН – ЮГ»', '1206100019366', '61', 'Ростовская область',
                        '42.21', ARRAY['42.21', '43.21'], '1'),
                       ('500100732259', 'entrepreneur', 'Иванов Иван', NULL, '311500110800019',
                        '50', NULL, NULL, ARRAY[]::text[], '2'),
                       ('4028045591', 'organization', NULL, '  ', '  ',
                        NULL, '', '', ARRAY[' ', NULL]::text[], '')
            """)

    config = Config("alembic.ini")
    command.upgrade(config, "head")
    command.upgrade(config, "head")

    with registry.engine.connect() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == ScriptDirectory.from_config(config).get_current_head()
        assert conn.scalar(text("SELECT to_regclass('raw_records') IS NOT NULL"))
        assert conn.scalar(text("SELECT to_regclass('main_0002_companies') IS NULL"))
        assert conn.scalar(text("SELECT payload FROM events WHERE event_id='legacy-event'")) == legacy_event
        assert conn.scalar(text("SELECT rule_id FROM triggers WHERE event_id='legacy-event'")) == "tender_winner_credit"
        assert conn.scalar(text("SELECT report FROM company_registry_snapshot")) == (report if load_snapshot else None)
        assert conn.scalar(text("SELECT count(*) FROM companies")) == (3 if load_snapshot else 0)
        if load_snapshot:
            assert conn.scalar(text("SELECT payload->>'full_name' FROM companies WHERE inn='6163219921'")) == (
                "Общество с ограниченной ответственностью Регион-Юг"
            )
            assert conn.execute(text("SELECT okved, is_main FROM company_okveds ORDER BY okved")).all() == [
                ("42.21", True), ("43.21", False)
            ]

    assert registry.registry_ready() is load_snapshot
    if load_snapshot:
        org = registry.get_company_by_inn("6163219921")
        assert org.ogrn == "1206100019366" and org.main_okved == "42.21" and org.region == "Ростовская область"
        assert registry.find_companies_by_okved("43.21") == [org]
        assert registry.companies_by_match_key(company_name_key("ООО Регион-Юг")) == [org]
        entrepreneur = registry.get_company_by_inn("500100732259")
        assert entrepreneur.ogrn is None and entrepreneur.ogrnip == "311500110800019" and entrepreneur.region == "50"
        unnamed = registry.get_company_by_inn("4028045591")
        assert unnamed.name == "4028045591" and unnamed.ogrn is None and unnamed.region is None
        assert unnamed.full_name is None and unnamed.short_name is None
        assert unnamed.main_okved is None and unnamed.additional_okveds == [] and unnamed.category is None
