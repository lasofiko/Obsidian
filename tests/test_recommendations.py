"""Recommendation projection, eligibility and manager actions."""
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from backend.main import app
from backend.models.contracts import Candidate
from backend.pipeline import build_event, event_id_for
from backend.processing import legacy_document, process_queue
from backend.recommendation_managers import token_hash
from backend.recommendation_policy import load_recommendation_policy
from backend.recommendation_projection import project_event, refresh_recommendations
from backend.repositories import registry
from backend.repositories.recommendations import BUSINESS_ZONE, encode_cursor, parse_cursor
from shared.contracts import Company, LocatedEvidence, RawRecord
from test_backend import isolated_db

INN = "6163219921"
OTHER = "7700000009"
NAME = "Контрольная компания"
POLICY, RULES, _ = load_recommendation_policy()
TODAY = datetime.now(BUSINESS_ZONE).date()
QUOTE = "Победитель закупки определён. Установлено обеспечение исполнения контракта."


def record_and_candidate(inn=INN, *, rule="construction_tender_won", key="tender:one", day=TODAY,
                         quote=QUOTE, attributes=None):
    raw = RawRecord(source="Тестовый источник", source_url=f"https://example.test/{key}",
                    source_record_id=key, text=quote, title="Проверочный документ")
    candidate = Candidate(status="verified", reason="Контрольный результат", event_key=key,
                          event_date=day, evidence=quote, event_type=rule, inn=inn,
                          description=quote, company_name=NAME, attributes=attributes or {},
                          evidence_items=[LocatedEvidence.from_text("decision", quote, raw.source_url, raw.text)])
    return raw, candidate


def projection(raw, candidate, proof_update=None):
    event = build_event(legacy_document(raw), candidate, list(RULES.values()))
    row = {"event_id": event.event_id, "payload": event.model_dump(mode="json"),
           "created_at": datetime.now(timezone.utc)}
    source = {"record": raw.model_dump(mode="json"), "quote": candidate.evidence,
              "document_id": raw.source_record_id, "candidate": candidate.model_dump(mode="json"),
              "candidate_status": "verified", "event_key": candidate.event_key}
    return project_event(row, [{**source, **(proof_update or {})}], POLICY, RULES)


def test_featured_configuration_and_windows():
    assert len(RULES) == 74
    assert [item.trigger_id for item in POLICY.active(TODAY)] == [
        "tender_winner_credit", "store_opening", "secured_tender_win"
    ]
    assert POLICY.rule_days["production_complex"] == 365
    future = TODAY + timedelta(days=1)
    item = POLICY.featured_triggers[0].model_copy(update={"starts_on": future, "ends_on": future})
    policy = POLICY.model_copy(update={"featured_triggers": [item]})
    assert not policy.active(TODAY) and policy.active(future) and not policy.active(future + timedelta(days=1))


def test_one_procurement_can_document_two_products_and_expire_them_separately():
    due = (TODAY + timedelta(days=2)).isoformat()
    raw, candidate = record_and_candidate(key="eis:32616569648:1", attributes={"security_due_on": due})
    projected = projection(raw, candidate)
    summary = projected["summary"].obj
    assert set(summary["rule_ids"]) == {"tender_winner_credit", "secured_tender_win"}
    assert summary["rule_windows"]["secured_tender_win"] == due
    assert summary["rule_windows"]["tender_winner_credit"] == (TODAY + timedelta(days=30)).isoformat()
    assert len(projected["evidence"].obj) == 1
    proof, = projected["evidence"].obj
    assert proof["fragments"][0]["quote"] == QUOTE
    assert proof["structured"]["winner_inn"] == INN
    assert proof["structured"]["purchase_number"] == "32616569648"


@pytest.mark.parametrize("event_type,rule_id,product,role,days,quote", [
    ("deferred_supply_delivered", "delivered_supply_factoring", "factoring", "supplier", 30,
     "Компания отгрузила товар, покупатель принял поставку с отсрочкой оплаты."),
    ("customs_security_required", "customs_payment_security", "customs_guarantee", "main_company", 14,
     "Компания подала таможенную декларацию. Требуется обеспечение таможенных платежей."),
    ("vat_refund_requested", "early_vat_refund_security", "vat_refund_guarantee", "main_company", 14,
     "Компания подала заявление на возмещение НДС в заявительном порядке. Требуется банковская гарантия."),
])
def test_new_psb_rules_keep_proof_and_recommendation_window(event_type, rule_id, product, role, days, quote):
    raw, candidate = record_and_candidate(rule=event_type, quote=quote,
                                          attributes={"channel": "news", "stage": "completed", "company_role": role})
    projected = projection(raw, candidate)
    summary = projected["summary"].obj
    assert not projected["needs_review"]
    assert summary["rule_products"] == {rule_id: [product]}
    assert summary["rule_windows"] == {rule_id: (TODAY + timedelta(days=days)).isoformat()}
    proof, = projected["evidence"].obj
    assert proof["url"] == str(raw.source_url)
    assert proof["fragments"][0]["quote"] == quote


def test_retail_trigger_requires_a_shop_instead_of_any_new_branch():
    raw, candidate = record_and_candidate(rule="business_opening",
                                          quote="Компания открыла новую торговую точку для розничных продаж.")
    projected = projection(raw, candidate)
    assert "store_opening" in projected["summary"].obj["rule_ids"]
    assert "trade_acquiring" in projected["summary"].obj["rule_products"]["store_opening"]
    generic_raw, generic = record_and_candidate(rule="business_opening", quote="Компания открыла новый офис.")
    event = build_event(legacy_document(generic_raw), generic, list(RULES.values()))
    assert event is None or all(trigger.rule_id != "store_opening" for trigger in event.triggers)


def test_private_recommendations_require_a_manager_without_accessing_the_database():
    client = TestClient(app)
    for path in ("/api/recommendations?view=working", "/api/recommendation-manager/preferences"):
        response = client.get(path)
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("attributes", [
    {"contract_status": "completed"}, {"contract_status": "cancelled"}, {"company_role": "customer"},
])
def test_completed_cancelled_and_customer_opportunities_require_review(attributes):
    raw, candidate = record_and_candidate(attributes=attributes)
    projected = projection(raw, candidate)
    assert projected["needs_review"]


@pytest.mark.parametrize("defect", ["wrong_inn", "nonliteral_quote", "mislocated_primary"])
def test_evidence_cannot_be_substituted_or_linked_to_another_company(defect):
    raw, candidate = record_and_candidate()
    candidate_payload = candidate.model_dump(mode="json")
    if defect == "wrong_inn":
        candidate_payload["inn"] = OTHER
    elif defect == "nonliteral_quote":
        candidate_payload["evidence_items"][0]["quote"] = "Другая строка."
    else:
        candidate_payload["evidence_items"][0]["start"] = 1
        candidate_payload["evidence_items"][0]["end"] += 1
    projected = projection(raw, candidate, {"candidate": candidate_payload})
    assert projected["needs_review"] and not projected["evidence"].obj


def test_keyset_cursor_validates_sort_and_preserves_cutoff():
    now = datetime.now(timezone.utc)
    cursor = encode_cursor("relevance", {"sort_value": 86.71, "company_id": INN}, "d" * 24, now)
    value, inn, snapshot, cutoff = parse_cursor(cursor, "relevance")
    assert str(value) == "86.71" and inn == INN and snapshot == "d" * 24 and cutoff == now
    with pytest.raises(ValueError):
        parse_cursor(cursor, "confidence")


def _manager():
    token = token_urlsafe(32)
    with registry.engine.begin() as conn:
        conn.execute(text("INSERT INTO recommendation_managers (id,name,token_hash) VALUES (:id,:name,:hash)"),
                     {"id": uuid4(), "name": "Проверка", "hash": token_hash(token)})
    return {"Authorization": f"Bearer {token}"}


def _publish(records):
    candidates = {raw.source_record_id: candidate for raw, candidate in records}
    result = process_queue(lambda: [raw for raw, _ in records], lambda _, raw: candidates[raw.source_record_id])
    assert not result["errors"], result
    refresh_recommendations()


def test_recommendation_api_paginates_and_matches_featured_counts(isolated_db):
    registry.import_companies([Company(inn=inn, name=NAME, region=region, as_of=TODAY)
                               for inn, region in [(INN, "Москва"), (OTHER, "Тульская область")]],
                              control_dataset=True)
    records = [
        record_and_candidate(key="eis:32616569648:1"),
        record_and_candidate(OTHER, key="eis:32616569649:1", day=TODAY - timedelta(days=1)),
        record_and_candidate(OTHER, rule="business_opening", key="store:one",
                             quote="Открылась новая торговая точка и ведутся розничные продажи."),
        record_and_candidate(key="eis:32616569650:1", day=TODAY - timedelta(days=65)),
        record_and_candidate(key="eis:32616569651:1", attributes={"contract_status": "fulfilled"}),
    ]
    _publish(records)
    client = TestClient(app)
    assert client.get("/api/recommendations", params={"view": "working"}).status_code == 401
    first = client.get("/api/recommendations", params={"limit": 1})
    assert first.status_code == 200, first.text
    data = first.json()
    assert data["total"] == 2 and data["next_cursor"]
    assert data["items"][0]["score"] <= 100
    assert data["items"][0]["factors"]["preference"]["value"] is None
    ids = {data["items"][0]["company_id"]}
    second = client.get("/api/recommendations", params={"limit": 1, "cursor": data["next_cursor"]}).json()
    assert second["items"][0]["company_id"] not in ids and second["next_cursor"] is None

    featured = client.get("/api/triggers/featured").json()
    assert [value["companies"] for value in featured] == [2, 1, 2]
    for trigger in featured:
        selection = client.get("/api/recommendations", params={"trigger_id": trigger["trigger_id"]}).json()
        assert selection["total"] == trigger["companies"]

    company = client.get("/api/recommendations", params={"search": INN}).json()["items"][0]
    detail = client.get(f"/api/recommendations/{company['id']}").json()
    assert detail["company"]["inn"] == INN and detail["events"][0]["evidence"][0]["fragments"][0]["quote"] == QUOTE
    assert {event["eligible"] for event in detail["events"]} == {True, False}

    proof = client.post("/api/assistant/explain", json={"kind": "recommendation", "reference": company["id"],
                                                       "question": "Какие доказательства есть?"})
    assert proof.status_code == 200 and proof.json()["mode"] == "card", proof.text
    assert any(item["quote"] == QUOTE for item in proof.json()["citations"])
    score = client.post("/api/assistant/explain", json={"kind": "recommendation", "reference": company["id"],
                                                       "question": "Какой приоритет?"})
    assert score.status_code == 200 and "из 100" in score.json()["answer"], score.text


def test_feedback_is_private_and_hidden_opportunity_does_not_hide_new_event(isolated_db):
    registry.import_companies([Company(inn=INN, name=NAME, region="Москва", as_of=TODAY),
                               Company(inn=OTHER, name=NAME, region="Тула", as_of=TODAY)], control_dataset=True)
    _publish([record_and_candidate(key="eis:32616569648:1"), record_and_candidate(OTHER, key="eis:32616569649:1")])
    client, a, b = TestClient(app), _manager(), _manager()
    assert client.post("/api/recommendation-manager/login", headers=a).status_code == 200
    preferences = client.put("/api/recommendation-manager/preferences", headers=a, json={"regions": ["Москва"]})
    assert preferences.status_code == 200
    left = client.get("/api/recommendations", params={"limit": 1}, headers=a).json()
    card = left["items"][0]
    assert card["company_id"] == INN and card["factors"]["preference"]["value"] == 100
    path = f"/api/recommendations/{card['id']}/interaction"
    for action in ["opened", "opened", "favorite", "irrelevant"]:
        assert client.put(path, headers=a, json={"action": action}).status_code == 204
    assert client.get("/api/recommendations", headers=a, params={"view": "favorite"}).json()["total"] == 1
    assert client.get("/api/recommendations", headers=b, params={"view": "favorite"}).json()["total"] == 0
    assert client.get("/api/recommendations", headers=a,
                      params={"limit": 1, "cursor": left["next_cursor"]}).status_code == 409
    assert client.put(path, headers=a, json={"action": "working"}).status_code == 204
    assert client.get("/api/recommendations", headers=a, params={"view": "working"}).json()["total"] == 1
    assert client.put(path, headers=a, json={"action": "working", "active": False}).status_code == 204
    assert client.put(path, headers=a, json={"action": "hidden"}).status_code == 204
    assert client.get("/api/recommendations", headers=a, params={"search": INN}).json()["total"] == 0
    _publish([record_and_candidate(key="eis:32616569650:1")])
    new_client = TestClient(app)
    assert new_client.get("/api/recommendation-manager/preferences", headers=a).json()["regions"] == ["Москва"]
    replacement, = new_client.get("/api/recommendations", headers=a, params={"search": INN}).json()["items"]
    assert replacement["id"] != card["id"] and replacement["favorite"]
    with registry.engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM recommendation_actions WHERE action='opened'")) == 1


def test_critical_risk_removes_offer_before_projection_catches_up(isolated_db):
    registry.import_companies([Company(inn=INN, name=NAME, as_of=TODAY)], control_dataset=True)
    _publish([record_and_candidate(key="eis:32616569648:1")])
    quote = f"Должник: {NAME}, ИНН {INN}, {TODAY}: подано заявление о банкротстве."
    raw, candidate = record_and_candidate(rule="bankruptcy_filing", key="bankruptcy:one", quote=quote,
                                          attributes={"channel": "official_export", "bankruptcy_filing": True})
    result = process_queue(lambda: [raw], lambda *_: candidate)
    assert result["published"] == 1
    client = TestClient(app)
    assert client.get("/api/recommendations").json()["total"] == 0
    refresh_recommendations()
    risk, = client.get("/api/recommendations", params={"view": "risk"}).json()["items"]
    assert risk["hold"] and risk["score"] is None


@pytest.mark.parametrize(("field", "value"), [
    ("changes_pct", None),
    ("contract_status", []),
    ("financial_periods", [{"year": 2024}, {"year": 2025}]),
])
def test_invalid_projection_does_not_block_other_recommendations(isolated_db, field, value):
    registry.import_companies([Company(inn=inn, name=NAME, as_of=TODAY) for inn in (INN, OTHER)],
                              control_dataset=True)
    original, candidate = record_and_candidate(key="eis:32616569648:1")
    event_id = event_id_for(candidate.event_key)
    client = TestClient(app)
    _publish([(original, candidate)])
    assert client.get(f"/api/recommendations/{event_id}").status_code == 200

    invalid = original.model_copy(update={"source_record_id": "bad-update"})
    broken = candidate.model_copy(update={"revision": 2, "attributes": {field: value}})
    good, other = record_and_candidate(OTHER, key="eis:32616569649:1")
    decisions = {invalid.source_record_id: broken, good.source_record_id: other}
    assert process_queue(lambda: [invalid, good], lambda _, raw: decisions[raw.source_record_id])["state"] == "finished"
    assert refresh_recommendations() == 2
    assert refresh_recommendations() == 0

    page = client.get("/api/recommendations")
    assert page.status_code == 200, page.text
    assert not page.json()["updating"]
    card, = page.json()["items"]
    assert card["company_id"] == OTHER
    assert client.get(f"/api/recommendations/{event_id}").status_code == 404
    assert client.get(f"/api/events/{event_id}").status_code == 200
    with registry.engine.connect() as conn:
        failed, reason = conn.exec_driver_sql(
            "SELECT event_id, reason FROM recommendation_projection_errors"
        ).one()
    assert failed == event_id and reason.startswith(f"{field}:")

    corrected = original.model_copy(update={"source_record_id": "corrected-update"})
    _publish([(corrected, candidate.model_copy(update={"revision": 3}))])
    assert client.get(f"/api/recommendations/{event_id}").status_code == 200
    assert client.get("/api/recommendations").json()["total"] == 2
    with registry.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM recommendation_projection_errors").scalar_one() == 0
