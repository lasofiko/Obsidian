import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from backend.api import mvp
from backend.main import app
from backend.models.contracts import Candidate
from backend.processing import process_queue
from backend.registry_demo import CASES, run_demo
from backend.repositories import registry
from backend.rules import Rule, triggers_for
from shared.contracts import Company, EventCandidate, Evidence, RawRecord


def test_sale_and_risk_rules():
    rules = [Rule(id=kind, event_type="test", verification_status="verified", type=kind)
             for kind in ("product", "risk")]
    candidate = Candidate(status="verified", event_type="test", reason="test", event_key="test",
                          evidence="test", company_name="test", inn="0000000000", description="test")
    assert [t.type for t in triggers_for(candidate, rules)] == ["product", "risk"]
    assert triggers_for(Candidate(status="unverified", reason="test", event_type="test"), rules) == []


def test_extended_signals_queue_api_risk_and_reapply(isolated_db, tmp_path):
    from datetime import date

    from backend.reapply_rules import reapply_rules
    from backend.signal_inputs import news_records
    from backend.models.contracts import RawDocument
    from ml.news_parser import NewsResult

    today = date.today()
    inn = "6163219921"
    name = "ООО Пример"
    registry.import_companies([Company(inn=inn, name=name, as_of=today)], control_dataset=True)
    evidence = f"{name}, ИНН {inn}, {today.isoformat()} расширила производство и закупила новое оборудование."
    document = RawDocument(document_id="news-test", text=evidence,
                           source={"name": "Новости", "url": "https://example.org/news/1"})
    result = NewsResult.model_validate_json(json.dumps({
        "document_id": document.document_id, "source": document.source.model_dump(mode="json"),
        "status": "extracted", "diagnostics": [], "events": [{
            "event_type": "production_expansion", "stage": "completed", "scope": "company",
            "company_name": name, "company_role": "main_company", "inn": inn,
            "event_date": today.isoformat(), "description": evidence, "evidence": evidence
        }]}))
    raw, parsed = tmp_path / "news.jsonl", tmp_path / "news-events.jsonl"
    raw.write_text(document.model_dump_json() + "\n")
    parsed.write_text(result.model_dump_json() + "\n")
    collect = lambda: news_records(raw, parsed)
    assert process_queue(collect=collect)["published"] == 1
    assert process_queue(collect=collect)["processed"] == 0
    client = TestClient(app)
    event, = client.get("/events").json()
    assert event["inn"] == inn
    selected, = client.get("/api/selection", params={"rule_id": "equipment_purchase", "product": "Лизинг оборудования"}).json()
    assert selected["event_id"] == event["event_id"] and selected["evidence"][0]["quote"] == evidence
    assert len(client.get("/notifications").json()) == 1
    assert len(client.get("/api/trigger-catalog").json()["rules"]) == 74
    assert client.get("/api/companies", params={"search": inn}).json()[0]["inn"] == inn
    assert reapply_rules()["changed"] == 0

    quote = f"Должник: {name}, ИНН {inn}, {today.isoformat()}: подано заявление о банкротстве."
    risk = RawRecord(source="ЕФРСБ", source_url="https://fedresurs.ru/message/test",
                     source_record_id="bankruptcy-test", text=quote,
                     metadata={"document_type": "structured_signal", "signal": {
                         "kind": "bankruptcy_filing", "inn": inn, "company_name": name,
                         "event_date": today.isoformat(), "evidence": quote}})
    assert process_queue(collect=lambda: [risk])["published"] == 1
    events = client.get("/api/events").json()
    opportunity = next(e for e in events if e["event_id"] == event["event_id"])
    assert opportunity["risk_review"]
    assert any(t["blocked"] for t in opportunity["triggers"] if t["credit"])
    assert any(t["blocked"] for t in client.get("/api/triggers").json() if t["event_id"] == event["event_id"])
    assert len(client.get("/api/selection", params={"signal_type": "risk", "has_risk": True}).json()) == 1
    assert len(client.get("/notifications").json()) == 2


@pytest.fixture
def isolated_db(monkeypatch, request):
    if os.getenv("FACTSCOPE_TEST_DB", os.getenv("OBSIDIAN_TEST_DB")) != "1":
        pytest.skip("Для интеграционного теста укажите FACTSCOPE_TEST_DB=1 в тестовой БД")
    schema = "test_" + uuid4().hex
    admin = create_engine("postgresql+psycopg://")
    with admin.begin() as conn:
        if conn.scalar(text("SELECT current_database()")) != "factscope_test":
            pytest.fail("Интеграционные тесты требуют отдельную БД factscope_test. Запустите make test.")
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    monkeypatch.setenv("PGOPTIONS", f"-csearch_path={schema}")
    registry.engine.dispose()
    try:
        command.upgrade(Config("alembic.ini"), getattr(request, "param", "head"))
        yield
    finally:
        registry.engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


def test_company_search_preserves_literal_substrings_and_pages_by_inn(isolated_db):
    rows = [
        Company(inn="6163219921", name="Контроль 100%_!", region="Ростовская область", as_of="2026-11-10"),
        Company(inn="616321992199", name="Контроль 100ab!", region="Ростовская область", as_of="2026-11-10"),
        Company(inn="9706008840", name="Поставщик 6163219921", region="Москва", as_of="2026-11-10"),
    ]
    registry.import_companies(rows)
    client = TestClient(app)

    def inns(**params):
        response = client.get("/api/companies", params=params)
        assert response.status_code == 200
        return [company["inn"] for company in response.json()]

    assert inns(search="%_!") == [rows[0].inn]
    assert inns(search=rows[0].inn) == [row.inn for row in rows]
    assert inns(region="Ростовская область", limit=1, after_inn=rows[0].inn) == [rows[1].inn]
    assert inns(region="Ростовская область", limit=1, offset=1) == [rows[1].inn]
    assert client.get("/api/companies", params={"after_inn": "foo"}).status_code == 422


def test_company_stats_remain_exact_after_import_and_direct_delete(isolated_db):
    client = TestClient(app)
    assert client.get("/api/stats").json()["companies"] == 0
    snapshot = {"version": "2026-11-10", "sha256": "audit", "saved": 1}
    original = Company(inn="6163219921", name="Компания", as_of=snapshot["version"])
    registry.import_companies([original], snapshot=snapshot)
    assert client.get("/api/stats").json()["companies"] == 1
    extra = Company(inn="9706008840", name="Компания", as_of=snapshot["version"])
    registry.import_companies([extra, original])
    assert client.get("/api/stats").json()["companies"] == 2
    with registry.engine.begin() as conn:
        assert conn.scalar(text("SELECT company_count FROM company_registry_totals WHERE singleton")) == 2
        conn.execute(text("DELETE FROM companies WHERE inn=:inn"), {"inn": original.inn})
    assert client.get("/api/stats").json()["companies"] == 1


def test_synthetic_contract_updates_through_worker_and_api(isolated_db):
    client = TestClient(app)
    assert run_demo(contract_terms="open")["published"] == 3
    response = client.get("/api/selection", params={"event_type": "procurement_contract_terms"})
    assert response.status_code == 200
    assert len(response.json()) == 3
    assert {rule_id for event in response.json() for trigger in event["triggers"]
            for rule_id in trigger["matched_rule_ids"]} == {
        "advance_return_security", "warranty_after_completion", "contract_guarantee_extension",
        "contract_guarantee_amount_increase", "contract_banking_support_required",
    }
    assert run_demo(contract_terms="open")["published"] == 0
    assert len(client.get("/notifications").json()) == 3
    assert run_demo(contract_terms="closed")["state"] == "finished"
    assert client.get("/api/selection", params={"event_type": "procurement_contract_terms"}).json() == []
    assert [notice["kind"] for notice in client.get("/notifications").json()] == (
        ["published"] * 3 + ["no_matching_rule"] * 3
    )
    assert run_demo(contract_terms="open")["published"] == 0
    assert not client.get("/events").json()


def test_admin_moderation_changes_feed_and_keeps_audit(isolated_db):
    from datetime import date

    from backend.database.events import save_result
    from backend.models.contracts import RawDocument
    from backend.pipeline import build_event
    from backend.reapply_rules import reapply_rules
    from backend.recommendation_managers import token_hash
    from backend.rules import load_rules

    admin_key, manager_key = "a" * 43, "b" * 43
    with registry.engine.begin() as conn:
        for token, can_moderate in ((admin_key, True), (manager_key, False)):
            conn.exec_driver_sql(
                "INSERT INTO recommendation_managers (id,name,token_hash,can_moderate) VALUES (%s,%s,%s,%s)",
                (uuid4(), "Проверяющий", token_hash(token), can_moderate),
            )
    client = TestClient(app, headers={"Authorization": f"Bearer {admin_key}"})
    assert TestClient(app).get("/api/admin/reviews/queue").status_code == 401
    assert TestClient(app).get("/api/admin/reviews/queue", headers={
        "Authorization": f"Bearer {manager_key}"}).status_code == 403
    assert client.get("/api/admin/session").json() == {"name": "Проверяющий"}

    inn = "6163219921"
    registry.import_companies([Company(inn=inn, name="ООО Реестр", as_of=date.today())], control_dataset=True)
    document = RawDocument(document_id="review-test", text="Комиссия признала победителя закупки.",
                           source={"name": "Протокол", "url": "https://example.org/review"})
    unverified = Candidate(status="unverified", event_key="review-test:1", inn=inn,
                           event_type="construction_tender_won", description=document.text,
                           reason="Нужна проверка протокола", evidence=document.text)
    save_result(document, unverified, None)
    row, = client.get("/api/admin/reviews/queue").json()
    candidate_url = f"/api/admin/candidates/{row['reference']}/review"
    verified = Candidate.model_validate(
        {**unverified.model_dump(), "status": "verified", "company_name": "ООО Реестр"})
    rules = load_rules()
    assert client.post(candidate_url, json={
        "request_id": str(uuid4()), "processed_at": row["processed_at"],
        "action": "hold", "comment": "Нужна сверка протокола",
    }).json() == {"outcome": "hold"}
    assert save_result(document, verified, build_event(document, verified, rules)) == 0
    row, = client.get("/api/admin/reviews/queue").json()
    assert row["outcome"] == "admin_hold" and client.get("/events").json() == []
    payload = {"request_id": str(uuid4()), "processed_at": row["processed_at"],
               "action": "approve", "comment": "Победитель и ИНН сверены"}
    assert client.post(candidate_url, json=payload).json() == {"outcome": "review_published"}
    assert client.post(candidate_url, json=payload).json() == {"outcome": "review_published"}
    assert client.get("/api/admin/reviews/queue").json() == []
    event, = client.get("/events").json()
    assert event["company_name"] == "ООО Реестр"
    assert len(client.get("/api/triggers").json()) == 1

    signal_url = f"/api/admin/signals/{event['event_id']}/review"
    decision = {"request_id": str(uuid4()), "revision": 2, "action": "withdraw", "comment": "Новая редакция"}
    assert client.post(signal_url, json=decision).status_code == 409
    assert client.post(signal_url, json={**decision, "revision": 1}).json() == {"outcome": "review_withdrawn"}
    assert client.get("/events").json() == client.get("/api/triggers").json() == []
    assert save_result(document, verified, build_event(document, verified, rules)) == 0
    assert reapply_rules(apply=True)["changed"] == 0
    assert client.get("/events").json() == []
    journal = client.get("/api/admin/reviews/journal").json()
    assert [row["action"] for row in journal] == ["withdraw", "approve", "hold"]
    assert [row["kind"] for row in client.get("/notifications").json()] == ["review_published", "review_withdrawn"]
    newer = verified.model_copy(update={"revision": 2})
    assert save_result(document, newer, build_event(document, newer, rules)) == 1
    other_inn = "0800002254"
    registry.import_companies([Company(inn=other_inn, name="ООО Второй участник", as_of=date.today())],
                              control_dataset=True)
    other = newer.model_copy(update={"inn": other_inn, "company_name": "ООО Второй участник"})
    other_doc = document.model_copy(update={"document_id": "other-review-test"})
    assert save_result(other_doc, other, build_event(other_doc, other, rules)) == 0
    assert client.get("/events").json() == []
    conflicts = client.get("/api/admin/reviews/queue").json()
    assert {row["candidate"]["inn"] for row in conflicts} == {inn, other_inn}
    chosen = next(row for row in conflicts if row["candidate"]["inn"] == inn)
    assert client.post(f"/api/admin/candidates/{chosen['reference']}/review", json={
        "request_id": str(uuid4()), "processed_at": chosen["processed_at"],
        "action": "approve", "comment": "Сверено с последней версией протокола",
    }).json() == {"outcome": "review_published"}
    assert save_result(other_doc, other, build_event(other_doc, other, rules)) == 0
    assert client.get("/events").json()[0]["inn"] == inn

    rejected_doc = document.model_copy(update={"document_id": "rejected-review-test"})
    rejected = unverified.model_copy(update={"event_key": "review-test:rejected"})
    save_result(rejected_doc, rejected, None)
    row, = client.get("/api/admin/reviews/queue").json()
    assert client.post(f"/api/admin/candidates/{row['reference']}/review", json={
        "request_id": str(uuid4()), "processed_at": row["processed_at"],
        "action": "reject", "comment": "Сигнал не подтверждён",
    }).json() == {"outcome": "reject"}
    replay = verified.model_copy(update={"event_key": rejected.event_key})
    assert save_result(rejected_doc, replay, build_event(rejected_doc, replay, rules)) == 0
    assert len(client.get("/events").json()) == 1
    assert client.get("/api/admin/reviews/queue").json() == []


@pytest.mark.parametrize("isolated_db", ["0002"], indirect=True)
def test_upgrade_populated_database(isolated_db):
    case = json.loads(CASES.read_text())[0]
    company = Company(inn=case["expected"]["inn"], name=case["expected"]["company_name"],
                      as_of=case["registry"]["checked_on"])
    with registry.engine.begin() as conn:
        conn.execute(text("INSERT INTO companies(inn, normalized_name, as_of, payload) "
                          "VALUES (:inn, :name, :as_of, CAST(:payload AS jsonb))"),
                     dict(inn=company.inn, name=company.name.lower(), as_of=company.as_of,
                          payload=company.model_dump_json()))
        payload = {"event_id": "migration-test", "triggers": [{"rule_id": "tender_winner_credit"}]}
        conn.execute(text("INSERT INTO events(event_id,payload) VALUES (:id, CAST(:payload AS jsonb))"),
                     dict(id=payload["event_id"], payload=json.dumps(payload)))
    config = Config("alembic.ini")
    command.upgrade(config, "head")
    command.upgrade(config, "head")
    from ml.entity_resolver import company_name_key
    assert registry.companies_by_match_key(company_name_key(company.name)) == [company]
    with registry.engine.connect() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == ScriptDirectory.from_config(config).get_current_head()
        assert conn.scalar(text("SELECT to_regclass('demo_materials') IS NOT NULL"))
        assert conn.scalar(text("SELECT payload FROM events WHERE event_id='migration-test'")) == payload
        assert conn.execute(text("SELECT rule_id FROM triggers WHERE event_id='migration-test'")).scalars().all() == ["tender_winner_credit"]


@pytest.mark.parametrize("isolated_db", ["0006"], indirect=True)
def test_upgrade_preserves_company_lookup_by_name(isolated_db):
    from backend.repositories.ml_registry import PostgresRegistry
    from ml.entity_resolver import company_name_key

    company = Company(inn="6163219921", name="ООО «Регион – Юг»", as_of="2026-11-10")
    with registry.engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO companies (inn, normalized_name, match_key, as_of, payload)
            VALUES (:inn, :name, 'ооо регион – юг', :as_of, CAST(:payload AS jsonb))
        """), dict(inn=company.inn, name=registry.normalized(company.name),
                   as_of=company.as_of, payload=company.model_dump_json()))
    command.upgrade(Config("alembic.ini"), "head")
    matched, = PostgresRegistry().by_name(company_name_key("ООО Регион-Юг"))
    assert matched.inn == company.inn


def test_registry_pipeline_api(isolated_db):
    client = TestClient(app)
    assert run_demo()["published"] == 1
    assert run_demo()["processed"] == 0
    company = client.get("/api/companies/6163219921").json()
    assert company["ogrn"] == "1206100019366"
    assert registry.get_company_by_inn(company["inn"]).ogrn == company["ogrn"]
    assert registry.get_company_by_inn("0000000000") is None
    assert client.get("/api/companies/0000000000").status_code == 404
    registry.import_companies([Company(inn="0800002254", name=company["name"], as_of=company["as_of"])])
    assert len(registry.find_companies_by_name(company["name"])) == 2
    event, = client.get("/api/events").json()
    assert client.get("/api/events/" + event["event_id"]).json()["sources"]
    trigger, = client.get("/api/triggers").json()
    assert trigger["rule_id"] == "tender_winner_credit"
    assert trigger["type"] == "sale"
    assert len(client.get("/notifications").json()) == 1


def test_selection_filters_and_evidence(isolated_db):
    client = TestClient(app)
    assert run_demo()["published"] == 1
    options = client.get("/api/selection/filters").json()
    assert options["rule_ids"] == ["tender_winner_credit"]
    company = client.get("/api/companies/6163219921").json()
    filters = {"search": "6163219921", "event_type": "construction_tender_won",
               "rule_id": "tender_winner_credit", "region": company["region"]}
    response = client.get("/api/selection", params=filters)
    assert response.status_code == 200
    event, = response.json()
    assert event["inn"] == "6163219921" and event["evidence"][0]["quote"]
    assert event["event_date"] == json.loads(CASES.read_text())[0]["event_date"]
    assert client.get("/api/selection", params={**filters, "region": "unknown"}).json() == []
    assert client.get("/api/companies", params={"search": "6163219921"}).json() == [company]


def test_published_event_stays_visible_when_company_leaves_registry(isolated_db):
    assert run_demo()["published"] == 1
    client = TestClient(app)
    original, = client.get("/api/selection").json()
    snapshot = {"version": "2026-12-04", "saved": 1, "sha256": "new-snapshot"}
    registry.import_companies([Company(inn="0800002254", name="Другая компания", as_of="2026-12-04")],
                              snapshot=snapshot)
    current, = client.get("/api/selection").json()
    assert current["event_id"] == original["event_id"] == client.get("/events").json()[0]["event_id"]
    assert current["region"] is current["category"] is current["okved"] is None
    for query in (current["inn"], current["company_name"]):
        assert client.get("/api/selection", params={"search": query}).json() == [current]
    assert client.get("/api/selection", params={"region": original["region"]}).json() == []
    assert client.get("/api/selection/filters").json()["rule_ids"] == ["tender_winner_credit"]


@pytest.mark.parametrize("isolated_db", ["0005"], indirect=True)
def test_upgrade_reconciles_previous_winner_decisions(isolated_db):
    from backend.pipeline import build_event
    from backend.models.contracts import RawDocument
    from backend.database.events import save_result
    from backend.rules import load_rules

    doc = RawDocument(document_id="old", text="Решение комиссии",
                      source={"name": "Протокол", "url": "https://example.org/old"})
    a, b = "6163219921", "0800002254"
    rules = load_rules()
    # Two active cards on 0005. Only the first has a conflicting report on record.
    with registry.engine.begin() as conn:
        for key in ("disputed", "undisputed"):
            candidate = Candidate(status="verified", event_key=key, inn=a, company_name="Компания А",
                                  event_type="construction_tender_won", description=doc.text,
                                  reason=doc.text, evidence=doc.text)
            event = build_event(doc, candidate, rules)
            conn.exec_driver_sql("INSERT INTO event_state VALUES (%s, 1)", (event.event_id,))
            conn.exec_driver_sql("INSERT INTO events(event_id,payload) VALUES (%s,%s::jsonb)",
                                 (event.event_id, event.model_dump_json()))
            trigger, = event.triggers
            conn.exec_driver_sql("INSERT INTO triggers(event_id,rule_id,payload) VALUES (%s,%s,%s::jsonb)",
                                 (event.event_id, trigger.rule_id, trigger.model_dump_json()))
            conn.exec_driver_sql("INSERT INTO notifications(event_id,revision,kind,payload) "
                                 "VALUES (%s,1,'published',%s::jsonb)", (event.event_id, event.model_dump_json()))
            if key == "disputed":
                second = candidate.model_copy(update={"inn": b, "company_name": "Компания Б"})
                conn.exec_driver_sql("INSERT INTO candidate_results(source_name,document_id,document,candidate,outcome) "
                                     "VALUES (%s,%s,%s::jsonb,%s::jsonb,'already_processed')",
                                     (doc.source.name, doc.document_id, doc.model_dump_json(), second.model_dump_json()))

    command.upgrade(Config("alembic.ini"), "head")
    client = TestClient(app)
    card, = client.get("/events").json()
    product, = client.get("/api/triggers").json()
    assert card["event_id"] == product["event_id"] == event.event_id
    notices = client.get("/notifications").json()
    assert [n["kind"] for n in notices] == ["published", "published", "winner_conflict"]
    assert notices[-1]["event_id"] == notices[0]["event_id"]
    row, = client.get("/candidates").json()
    assert row["outcome"] == "winner_conflict"
    assert row["candidate"]["inn"] == b

    # A different winner arriving after upgrade must also retract the legacy card.
    challenger = candidate.model_copy(update={"inn": b, "company_name": "Компания Б"})
    new_doc = doc.model_copy(update={"document_id": "new"})
    save_result(new_doc, challenger, build_event(new_doc, challenger, rules))
    assert client.get("/events").json() == client.get("/api/triggers").json() == []
    notice, = client.get("/notifications", params={"after": notices[-1]["id"]}).json()
    assert (notice["kind"], notice["event_id"]) == ("winner_conflict", card["event_id"])


def test_full_snapshot_uses_registry_search_and_rolls_back_an_incomplete_update(isolated_db):
    company = Company(inn="6163219921", name="ООО Регион-Юг", as_of="2026-11-10",
                      main_okved="43.21", additional_okveds=["43.21", "43.22"])
    report = {"version": "2026-11-10", "saved": 1, "sha256": "original"}
    assert registry.import_companies([company], snapshot=report)["status"] == "loaded"
    assert registry.import_companies([], snapshot=report)["status"] == "already_loaded"
    assert [row.inn for row in registry.find_companies_by_okved("43.22")] == [company.inn]

    broken = {"version": "2026-12-10", "saved": 2, "sha256": "broken"}
    with pytest.raises(ValueError, match="Снимок неполный"):
        registry.import_companies([], snapshot=broken)
    assert registry.get_company_by_inn(company.inn).as_of == company.as_of
    assert [row.inn for row in registry.find_companies_by_okved("43.21")] == [company.inn]


def test_multiple_sources_ambiguous_and_retry(isolated_db):
    assert run_demo()["published"] == 1
    client = TestClient(app)
    published = client.get("/api/events").json()[0]
    document = RawRecord(source="Тестовый источник", source_record_id="test-2",
                         source_url="https://example.org/test-2", text="Тестовая цитата")
    event_key = json.loads(CASES.read_text())[0]["procurement_number"]

    def extract(key, record):
        return EventCandidate(raw_record_id=key, event_key=event_key, event_type=published["event_type"],
                              description=published["description"], company_name=published["company_name"],
                              inn=published["inn"], identification="matched", verification="verified",
                              reason="Тест", evidence=[Evidence(source_url=record.source_url, quote=record.text)])

    result = process_queue(lambda: [document], extract)
    assert result["state"] == "finished"
    assert result["published"] == 0
    sources = client.get("/api/events/" + published["event_id"]).json()["sources"]
    assert len(sources) == 2
    assert client.get("/api/selection").json()[0]["sources"] == sources
    assert client.get("/api/selection", params={"source": "Тестовый источник"}).json()[0]["sources"] == sources
    assert client.get("/api/selection", params={"source": "Неизвестный источник"}).json() == []
    assert len(client.get("/notifications").json()) == 1

    # Более новая ревизия с исходной карточкой сохраняет второе подтверждение.
    case = json.loads(CASES.read_text())[0]
    original = case["raw_document"]
    updated = dict(original, document_id="unchanged-revision-2")
    def replay(key, record):
        return extract(key, record).model_copy(update={
            "revision": 2, "evidence": [Evidence(source_url=record.source_url, quote=case["expected"]["evidence"])]
        })

    assert process_queue(lambda: [updated], replay)["processed"] == 1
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
    error = client.get("/api/pipeline/status").json()["error"]
    assert "Ошибка сбора источника (OSError)" in error
    assert "контрольная ошибка" not in error


def test_revision_keeps_trigger_date_and_cancellation_blocks_replay(isolated_db):
    assert run_demo()["published"] == 1
    client = TestClient(app)
    original_trigger, = client.get("/api/triggers").json()
    original_notice, = client.get("/notifications").json()
    case = json.loads(CASES.read_text())[0]
    document = case["raw_document"]

    def updated(_, record):
        return Candidate(status="verified", reason="Контрольный повтор", revision=2,
                         event_key=case["procurement_number"], event_type="construction_tender_won",
                         company_name=case["expected"]["company_name"], inn=case["registry"]["query"],
                         description=document["text"], evidence=case["expected"]["evidence"])

    assert process_queue(lambda: [{**document, "document_id": "revision-2"}], updated)["processed"] == 1
    assert client.get("/api/triggers").json() == [original_trigger]
    assert client.get("/notifications").json() == [original_notice]

    def cancel(_, record):
        return Candidate(status="cancelled", reason="Контрольная отмена", revision=3,
                         event_key=case["procurement_number"], evidence=record.text)

    cancellation = {**document, "document_id": "cancelled", "text": "Решение отменено."}
    assert process_queue(lambda: [cancellation], cancel)["processed"] == 1
    assert process_queue(lambda: [cancellation], cancel)["processed"] == 0
    assert process_queue(lambda: [{**document, "document_id": "replay"}], updated)["processed"] == 1
    assert client.get("/events").json() == []
    assert client.get("/api/triggers").json() == []
    notices = client.get("/notifications", params={"after": original_notice["id"]}).json()
    assert [notice["kind"] for notice in notices] == ["cancelled"]


@pytest.mark.parametrize("date_correction", [True, False], ids=["date", "quote"])
def test_material_revision_updates_notice_without_resetting_rule(isolated_db, date_correction):
    assert run_demo()["published"] == 1
    client = TestClient(app)
    original, = client.get("/api/selection").json()
    original_trigger, = client.get("/api/triggers").json()
    original_notice, = client.get("/notifications").json()
    case = json.loads(CASES.read_text())[0]
    document = case["raw_document"]
    quote = case["expected"]["evidence"] if date_correction else "Уточняющее свидетельство."
    corrected = {**document, "document_id": "correction-2", "text": document["text"] + "\n" + quote}

    def extract(_, record):
        return Candidate(status="verified", reason="Подтверждённое уточнение", revision=2,
                         event_key=case["procurement_number"], event_type=original["event_type"],
                         company_name=original["company_name"], inn=original["inn"],
                         description=original["description"], event_date="2026-12-03" if date_correction else None,
                         evidence=quote)

    assert process_queue(lambda: [corrected], extract)["processed"] == 1
    assert process_queue(lambda: [corrected], extract)["processed"] == 0
    current, = client.get("/api/selection").json()
    notice, = client.get("/notifications", params={"after": original_notice["id"]}).json()
    assert notice["kind"] == "updated" and notice["revision"] == 2
    assert current["event_date"] == ("2026-12-03" if date_correction else original["event_date"])
    assert notice["payload"]["event_date"] == current["event_date"]
    assert notice["payload"]["evidence"] == current["evidence"] == [{"source_url": document["source"]["url"], "quote": quote}]
    assert client.get("/api/selection/filters").json()["event_dates"] == [current["event_date"]]
    assert client.get("/api/triggers").json() == [original_trigger]


@pytest.mark.parametrize(
    ("published_at", "lot", "cancelled"),
    [("2026-12-04T09:00:00+03:00", "1", True), ("2026-12-02T09:00:00+03:00", "1", False),
     ("2026-12-04T09:00:00+03:00", "2", False)],
    ids=["later-matching-document", "older-document", "wrong-lot"],
)
def test_worker_binds_separate_cancellation_to_publication(isolated_db, published_at, lot, cancelled):
    registry.import_companies([Company(inn="6163219921", name="Компания А", as_of="2026-12-04")],
                              control_dataset=True)
    purchase_number = "32400000001"
    protocol = dict(purchase_number=purchase_number, protocol_number="TEST-01", kind="final",
                    representation="pdf", revision="1")
    final = RawRecord(source="РАД", source_url="https://tender.lot-online.ru/example/final",
                      source_record_id="winner", text="Комиссия признала победителя.",
                      published_at="2026-12-03T09:00:00+03:00", metadata={"protocol": protocol})
    winner = Candidate(status="verified", reason="Подтверждено", event_key=f"eis:{purchase_number}:1",
                       event_type="construction_tender_won", inn="6163219921", company_name="Компания А",
                       description=final.text, evidence=final.text)
    assert process_queue(lambda: [final], lambda *_: winner)["published"] == 1
    cancellation = RawRecord(
        source="РАД", source_url="https://tender.lot-online.ru/example/cancellation", source_record_id="cancellation",
        text=f"Комиссия решила отменить итоговый протокол № TEST-01 закупки № {purchase_number} по лоту №{lot}.",
        published_at=published_at, metadata={"protocol": {**protocol, "kind": "cancellation", "protocol_number": "TEST-02"}},
    )
    assert process_queue(lambda: [cancellation])["processed"] == 1
    client = TestClient(app)
    verdicts = {row["document_id"]: row["candidate"] for row in client.get("/candidates").json()}
    assert verdicts["cancellation"]["status"] == ("cancelled" if cancelled else "unverified")
    assert bool(client.get("/events").json()) is not cancelled
    notices = client.get("/notifications").json()
    assert [notice["kind"] for notice in notices] == (["published", "cancelled"] if cancelled else ["published"])
    if cancelled:
        assert notices[-1]["revision"] == 2
        replay = final.model_copy(update={"source_record_id": "replay"})
        assert process_queue(lambda: [replay], lambda *_: winner)["published"] == 0
        assert client.get("/events").json() == []


def expire_queue_retries():
    with registry.engine.begin() as conn:
        conn.execute(text("UPDATE raw_records SET next_attempt_at=now() WHERE next_attempt_at IS NOT NULL"))
        conn.execute(text("UPDATE processing_cooldowns SET retry_at=now()"))


def test_invalid_document_and_ml_error_do_not_block_queue(isolated_db):
    registry.import_companies([Company(inn="6163219921", name="Контроль", as_of="2026-12-04")],
                              control_dataset=True)
    record = RawRecord(source="Тест", source_record_id="retry", source_url="https://example.org/retry",
                       text="Документ для проверки повтора")
    next_record = record.model_copy(update={"source_record_id": "next"})

    def extract(_, raw):
        if raw.source_record_id == "retry":
            raise RuntimeError("Временная ошибка ML")
        return Candidate(status="unverified", reason="Контрольный документ")

    result = process_queue(lambda: [{}, record, next_record], extract)
    assert result["state"] == "error"
    assert result["processed"] == 1
    assert any("Некорректный исходный документ" in error for error in result["errors"])
    assert any("Временная ошибка ML" in error for error in result["errors"])
    assert TestClient(app).get("/api/stats").json()["pending"] == 1

    def unavailable():
        raise OSError("Источник недоступен")

    assert process_queue(unavailable, lambda *_: Candidate(status="unverified", reason="Повтор"))["processed"] == 0
    expire_queue_retries()
    retry = process_queue(unavailable, lambda *_: Candidate(status="unverified", reason="Повтор"))
    assert retry["processed"] == 1
    assert TestClient(app).get("/api/stats").json()["pending"] == 0


def test_database_unavailable_returns_503(monkeypatch):
    def unavailable():
        raise OperationalError(None, None, RuntimeError("Контрольный сбой БД"))

    monkeypatch.setattr(mvp.engine, "connect", unavailable)
    client = TestClient(app)
    assert client.get("/health").status_code == 503
    assert client.get("/api/events").status_code == 503
    assert client.post("/api/pipeline/run").status_code == 503


def test_worker_publishes_and_retracts_rad_protocol_without_model(isolated_db, monkeypatch):
    from unittest.mock import Mock
    from backend import ml_integration
    from ml.test_extractor import RAD_TEXT, INN

    classify = Mock(side_effect=AssertionError("Протокол РАД должен обрабатываться локально"))
    monkeypatch.setattr(ml_integration, "classify_protocol", classify)
    registry.import_companies([Company(inn=INN, name="ООО «ТМ»", as_of="2026-11-10")], control_dataset=True)
    doc = {"document_id": "rad-worker", "source": {"name": "РАД", "url": "https://tender.lot-online.ru/test"},
           "text": RAD_TEXT}
    client = TestClient(app)
    assert process_queue(lambda: [doc])["published"] == 1
    assert process_queue(lambda: [doc])["processed"] == 0
    card, = client.get("/events").json()
    product, = client.get("/api/triggers").json()
    assert card["inn"] == product["inn"] == INN
    assert product["rule_id"] == "tender_winner_credit"

    updated = {**doc, "text": RAD_TEXT + "\nРедакция №2\nИтоги закупки отменены."}
    assert process_queue(lambda: [updated])["errors"] == []
    assert client.get("/events").json() == client.get("/api/triggers").json() == []
    assert [n["kind"] for n in client.get("/notifications").json()] == ["published", "cancelled"]
    assert {c["outcome"] for c in client.get("/candidates").json()} == {"published", "cancelled"}
    classify.assert_not_called()


def test_manual_pipeline_reports_busy_while_lock_is_held(isolated_db):
    with registry.engine.begin() as lock:
        lock.execute(text("SELECT pg_advisory_xact_lock(6247981)"))
        assert TestClient(app).post("/api/pipeline/run").json() == {"state": "busy"}


def test_streamlit_renders_published_event(isolated_db, monkeypatch):
    import requests
    from streamlit.testing.v1 import AppTest

    assert run_demo()["published"] == 1
    client = TestClient(app)
    monkeypatch.setenv("API_URL", "http://testserver")
    monkeypatch.setenv("FACTSCOPE_FRONTEND_MODE", "api")

    def get(url, *, timeout, params=None):
        assert url.startswith("http://testserver/api/selection") or url in (
            "http://testserver/candidates", "http://testserver/api/data-status",
            "http://testserver/notifications")
        return client.get(url, params=params)

    monkeypatch.setattr(requests, "get", get)
    page = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "frontend" / "app.py"))
    page.query_params["page"] = "feed"
    page.run()
    assert not page.exception and not page.error
    assert any("ИНН 6163219921" in entry.value for entry in page.html)
    page.text_input(key="studio_filter_search").set_value("0000000000").run()
    assert any("Подходящих событий нет" in entry.value for entry in page.info)
    page.text_input(key="studio_filter_search").set_value("6163219921").run()
    assert not page.exception and not page.error
    assert any("ИНН 6163219921" in entry.value for entry in page.html)
    assert any("Победа в строительном тендере" in entry.value for entry in page.html)
    event, = client.get("/api/selection", params={"search": "6163219921"}).json()
    permalink = client.get(f"/api/events/{event['event_id']}")
    assert permalink.status_code == 200 and permalink.json()["evidence"] == event["evidence"]
    card_key = f"v5_event_event:{event['event_id']}"
    page.query_params["selected"] = f"event:{event['event_id']}"
    page.run()
    assert not page.exception and any(entry.value == "6163219921" for entry in page.code)
    page.button(key=f"{card_key}_open_source").click().run()
    assert not page.exception
    assert any(link.proto.url == event["sources"][0]["url"] for link in page.get("link_button"))


def test_worker_uses_postgres_matcher_and_retries_model_errors(isolated_db, monkeypatch):
    from backend import ml_integration
    from backend.repositories.ml_registry import PostgresRegistry
    from ml.classifier import ClassificationError
    from ml.test_extractor import COMPANY, INN, document, facts

    registry.import_companies([Company(inn=INN, name=COMPANY, region="Москва",
                                       as_of="2026-12-04", main_okved="41.20")], control_dataset=True)
    matched, = PostgresRegistry().by_name("ооо тестмонтаж")
    assert (matched.inn, matched.region, matched.okved) == (INN, "Москва", ("41.20",))
    raw = document().model_dump()

    def offline(_):
        raise ClassificationError("Тест: шлюз временно недоступен")

    monkeypatch.setattr(ml_integration, "classify_protocol", offline)
    assert process_queue(collect=lambda: [raw])["state"] == "error"
    client = TestClient(app)
    assert client.get("/api/stats").json()["pending"] == 1
    monkeypatch.setattr(ml_integration, "classify_protocol", lambda _: facts())
    assert process_queue(collect=tuple)["published"] == 0
    expire_queue_retries()
    assert process_queue(collect=lambda: [])["published"] == 1
    event, = client.get("/events").json()
    assert (event["inn"], event["triggers"][0]["rule_id"]) == (INN, "tender_winner_credit")
    assert process_queue(collect=lambda: [raw])["processed"] == 0
    assert len(client.get("/notifications").json()) == 1


def test_worker_continues_local_extraction_after_gateway_rate_limit(isolated_db, monkeypatch):
    from unittest.mock import Mock
    from backend import ml_integration
    from ml.llm_adapter import GatewayError
    from ml.test_extractor import COMPANY, INN, RAD_TEXT, document, facts
    registry.import_companies([Company(inn=INN, name=COMPANY, as_of="2026-12-04")], control_dataset=True)
    raw = document().model_dump()
    classify = Mock(side_effect=GatewayError(429, "parallel requests"))
    monkeypatch.setattr(ml_integration, "classify_protocol", classify)
    local = {"document_id": "local-rad", "source": {"name": "РАД", "url": "https://tender.lot-online.ru/example"},
             "text": RAD_TEXT}
    result = process_queue(collect=lambda: [raw, {**raw, "document_id": "second"}, local])
    assert result["state"] == "error" and result["processed"] == result["published"] == 1
    assert classify.call_count == 1
    assert len(result["errors"]) == 1
    client = TestClient(app)
    assert client.get("/api/stats").json()["pending"] == 2
    assert client.get("/api/selection").json()[0]["sources"] == [local["source"]]
    assert process_queue(collect=tuple)["processed"] == 0
    assert classify.call_count == 1
    expire_queue_retries()
    monkeypatch.setattr(ml_integration, "classify_protocol", lambda _: facts(outcome="irrelevant"))
    assert process_queue(collect=tuple)["processed"] == 2
    assert client.get("/api/stats").json()["pending"] == 0


@pytest.mark.parametrize("reverse", [False, True], ids=["A-then-B", "B-then-A"])
def test_winner_conflict_and_resolution(isolated_db, reverse):
    client = TestClient(app)
    a, b = "6163219921", "0800002254"
    if reverse:
        a, b = b, a
    registry.import_companies([Company(inn=i, name="Компания " + i, as_of="2026-11-10") for i in (a, b)],
                              control_dataset=True)

    def report(inn, source, revision=1):
        raw = RawRecord(source=source, source_record_id="protocol", source_url=f"https://example.org/{source}",
                        text=f"{source}: комиссия признала победителем компанию с ИНН {inn}.")
        candidate = Candidate(status="verified", event_key="eis:32009302542:4", revision=revision,
                              event_type="construction_tender_won", inn=inn, company_name="Компания " + inn,
                              description=raw.text, evidence=raw.text, reason="Проверено по реестру")
        run = process_queue(lambda: [raw], lambda *_: candidate)
        assert run["errors"] == []
        return run["processed"]

    assert report(a, "first") == report(a, "mirror") == 1
    card, = client.get("/events").json()
    trigger, = client.get("/api/triggers").json()
    notice, = client.get("/notifications").json()
    assert card["inn"] == trigger["inn"] == a
    assert notice["kind"] == "published"
    assert {r["outcome"] for r in client.get("/candidates").json()} == {"published", "already_processed"}
    assert report(b, "other") == 1
    assert report(a, "first") == report(b, "other") == 0
    # Even if a source replaces the file at the same URL and ID, keep both decisions.
    assert report(b, "first") == 1
    assert client.get("/events").json() == client.get("/api/triggers").json() == []
    conflict, = client.get("/notifications", params={"after": notice["id"]}).json()
    assert (conflict["kind"], conflict["event_id"], conflict["revision"]) == ("winner_conflict", card["event_id"], 1)
    assert conflict["payload"]["inns"] == sorted((a, b))
    rows = client.get("/candidates").json()
    assert len(rows) == 4
    assert {r["candidate"]["inn"] for r in rows if r["source"]["name"] == "first"} == {a, b}
    assert all(r["outcome"] == "winner_conflict" and "разные ИНН" in r["candidate"]["reason"] for r in rows)

    assert report(b, "resolution", revision=2) == report(a, "late-old") == 1
    card, = client.get("/events").json()
    trigger, = client.get("/api/triggers").json()
    assert card["inn"] == trigger["inn"] == b
    restored, = client.get("/notifications", params={"after": conflict["id"]}).json()
    assert (restored["kind"], restored["revision"]) == ("published", 2)
    late, = [r for r in client.get("/candidates").json() if r["source"]["name"] == "late-old"]
    assert late["outcome"] == "stale"


@pytest.mark.parametrize("mode", ["snapshot", "control"])
@pytest.mark.parametrize("known", [True, False], ids=["known-inn", "unknown-inn"])
def test_registry_arrives_after_protocol(isolated_db, monkeypatch, mode, known):
    from unittest.mock import Mock
    from backend import ml_integration
    from ml.test_extractor import COMPANY, INN, document, facts

    classify = Mock(return_value=facts())
    monkeypatch.setattr(ml_integration, "classify_protocol", classify)
    client = TestClient(app)
    raw = document()
    other = Company(inn="0800002254", name="Другая компания", as_of="2026-11-10")
    assert not registry.registry_ready()
    waiting = process_queue(lambda: [raw])
    assert waiting["processed"] == 0 and waiting["state"] == "waiting_for_registry"
    assert client.get("/api/pipeline/status").json()["waiting_for_registry"] is True
    registry.import_companies([other])  # An incremental row does not establish completeness.
    assert not registry.registry_ready()
    assert process_queue(collect=tuple)["processed"] == 0
    assert client.get("/api/stats").json()["pending"] == 1
    assert client.get("/candidates").json() == client.get("/notifications").json() == []
    classify.assert_not_called()
    company = Company(inn=INN, name=COMPANY, as_of=other.as_of) if known else other
    if mode == "snapshot":
        registry.import_companies([company], snapshot={"version": "2026-11-10", "sha256": "test", "saved": 1})
    else:
        registry.import_companies([company], control_dataset=True)
    assert registry.registry_ready()
    result = process_queue(collect=tuple)
    assert (result["processed"], result["published"], result["errors"]) == (1, int(known), [])
    assert process_queue(collect=tuple)["processed"] == 0
    assert client.get("/api/stats").json()["pending"] == 0
    classify.assert_called_once()
    row, = client.get("/candidates").json()
    assert row["document_id"] == raw.document_id
    assert row["outcome"] == ("published" if known else "unverified")
    assert row["candidate"]["status"] == ("verified" if known else "unverified")
    if not known:
        assert "отсутствует" in row["candidate"]["reason"]
    assert [e["inn"] for e in client.get("/events").json()] == ([INN] if known else [])
    assert [t["inn"] for t in client.get("/api/triggers").json()] == ([INN] if known else [])
    assert [n["kind"] for n in client.get("/notifications").json()] == (["published"] if known else [])


@pytest.mark.parametrize("mode", ["snapshot", "control"])
def test_failed_first_import_does_not_mark_registry_ready(isolated_db, mode):
    company = Company(inn="6163219921", name="Контроль", as_of="2026-11-10")

    def incomplete():
        yield company
        raise OSError("Потерян источник реестра")

    options = ({"snapshot": {"version": "2026-11-10", "sha256": "test", "saved": 2}}
               if mode == "snapshot" else {"control_dataset": True})
    with pytest.raises(OSError, match="Потерян источник"):
        registry.import_companies(incomplete(), batch_size=1, **options)
    assert not registry.registry_ready()
    assert registry.get_company_by_inn(company.inn) is None


def test_scheduler_runs_twice_in_separate_process(isolated_db):
    import subprocess
    import sys
    import time

    # Изолированная очередь и пустой источник позволяют проверить именно расписание.
    program = ("from functools import partial\n"
               "from backend import worker\n"
               "worker.process_queue = partial(worker.process_queue, collect=tuple)\n"
               "worker.main()")
    env = dict(os.environ, POLL_INTERVAL_SECONDS="1", SOURCE_INGEST_INTERVAL_SECONDS="0")
    process = subprocess.Popen([sys.executable, "-c", program], env=env)
    try:
        deadline = time.monotonic() + 20
        client = TestClient(app)
        while time.monotonic() < deadline:
            assert process.poll() is None
            run = client.get("/api/pipeline/status").json()
            if run and run["id"] >= 2 and run["finished_at"]:
                assert run["error"] is None
                break
            time.sleep(0.1)
        else:
            pytest.fail("Worker не завершил два прохода за 20 секунд")
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
