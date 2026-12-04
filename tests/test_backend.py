import os
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from backend.main import app
from backend.models.contracts import Candidate
from backend.registry_demo import run_demo
from backend.repositories import registry
from backend.rules import Rule, triggers_for
from shared.contracts import Company


def test_sale_and_risk_rules():
    rules = [Rule(id=kind, event_type="test", verification_status="verified", type=kind)
             for kind in ("product", "risk")]
    candidate = Candidate(status="verified", event_type="test", reason="test", event_key="test",
                          evidence="test", company_name="test", inn="0000000000", description="test")
    assert [t.type for t in triggers_for(candidate, rules)] == ["product", "risk"]
    assert triggers_for(Candidate(status="unverified", reason="test", event_type="test"), rules) == []


@pytest.fixture
def isolated_db(monkeypatch):
    if os.getenv("OBSIDIAN_TEST_DB") != "1":
        pytest.skip("Для интеграционного теста укажите OBSIDIAN_TEST_DB=1 в тестовой БД")
    schema = "test_" + uuid4().hex
    admin = create_engine("postgresql+psycopg://")
    with admin.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    monkeypatch.setenv("PGOPTIONS", f"-csearch_path={schema}")
    registry.engine.dispose()
    try:
        command.upgrade(Config("alembic.ini"), "head")
        yield
    finally:
        registry.engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


def test_registry_pipeline_api(isolated_db):
    client = TestClient(app)
    assert run_demo()["published"] == 1
    assert run_demo()["processed"] == 0
    company = client.get("/api/companies/6163219921").json()
    assert company["ogrn"] == "1206100019366"
    registry.import_companies([Company(inn="0800002254", name=company["name"], as_of=company["as_of"])])
    assert len(registry.find_companies_by_name(company["name"])) == 2
    event, = client.get("/api/events").json()
    assert client.get("/api/events/" + event["event_id"]).json()["sources"]
    trigger, = client.get("/api/triggers").json()
    assert trigger["rule_id"] == "tender_winner_credit"
    assert trigger["type"] == "sale"
    assert len(client.get("/notifications").json()) == 1


def test_multiple_sources_ambiguous_and_retry(isolated_db):
    from backend.processing import process_queue
    from shared.contracts import EventCandidate, Evidence, RawRecord

    assert run_demo()["published"] == 1
    client = TestClient(app)
    published = client.get("/api/events").json()[0]
    document = RawRecord(source="Тестовый источник", source_record_id="test-2",
                         source_url="https://example.org/test-2", text="Тестовая цитата")
    from backend.registry_demo import CASES
    import json

    event_key = json.loads(CASES.read_text())[0]["procurement_number"]

    def extract(key, record):
        return EventCandidate(raw_record_id=key, event_key=event_key, event_type=published["event_type"],
                              description=published["description"], company_name=published["company_name"],
                              inn=published["inn"], identification="matched", verification="verified",
                              reason="Тест", evidence=[Evidence(source_url=record.source_url, quote=record.text)])

    result = process_queue(lambda: [document], extract)
    assert result["state"] == "finished"
    assert result["published"] == 0
    assert len(client.get("/api/events/" + published["event_id"]).json()["sources"]) == 2
    assert len(client.get("/notifications").json()) == 1

    def ambiguous(key, record):
        return extract(key, record).model_copy(update={"identification": "ambiguous", "event_key": "other"})

    other = document.model_copy(update={"source_record_id": "other"})
    assert process_queue(lambda: [other], ambiguous)["processed"] == 1
    assert client.get("/api/stats").json()["triggers"] == 1

    def unavailable():
        raise OSError("контрольная ошибка")

    assert process_queue(unavailable, extract)["state"] == "error"
    assert "контрольная ошибка" in client.get("/api/pipeline/status").json()["error"]
