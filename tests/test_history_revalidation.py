"""Verify that revalidation corrects published history and preserves the source records."""
from datetime import date
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend import ml_integration
from backend.main import app
from backend.models.contracts import Candidate
from backend.pipeline import event_id_for
from backend.processing import process_queue
from backend.recommendation_projection import refresh_recommendations
from backend.repositories import registry
from backend.revalidate_history import revalidate_history
from ml.test_extractor import PURCHASE, SCOPE, facts
from shared.contracts import Company, RawRecord
from test_backend import isolated_db
from test_cancellation_order import protocols
from test_recommendations import INN, NAME, record_and_candidate


def _candidates(client):
    return {row["document_id"]: row for row in client.get("/candidates").json()}


@pytest.mark.parametrize("admin_kept", [False, True])
def test_revalidation_withdraws_false_bankruptcy_and_restores_credit(isolated_db, admin_kept):
    today = date.today()
    registry.import_companies([Company(inn=INN, name=NAME, as_of=today)], control_dataset=True)
    opportunity, credit = record_and_candidate(key="eis:32616569648:1")
    quote = f"Должник: {NAME}, ИНН {INN}, {today}. Заявление о банкротстве не подано."
    old_record, false_risk = record_and_candidate(
        rule="bankruptcy_filing", key="signal:historical-bankruptcy", day=today, quote=quote,
        attributes={"channel": "official_export", "bankruptcy_filing": True},
    )
    old_record = RawRecord(
        source="ЕФРСБ", source_url="https://fedresurs.ru/message/test",
        source_record_id=old_record.source_record_id, text=quote,
        metadata={"document_type": "structured_signal", "signal": {
            "kind": "bankruptcy_filing", "inn": INN, "company_name": NAME,
            "event_date": today.isoformat(), "evidence": quote,
        }},
    )
    false_risk = false_risk.model_copy(update={"evidence_items": []})
    decisions = {opportunity.source_record_id: credit, old_record.source_record_id: false_risk}
    published = process_queue(lambda: [opportunity, old_record], lambda _, record: decisions[record.source_record_id])
    assert (published["state"], published["published"]) == ("finished", 2)
    refresh_recommendations()

    credit_id = event_id_for(credit.event_key)
    risk_id = event_id_for(false_risk.event_key)
    client = TestClient(app)
    initial_events = client.get("/events").json()
    assert {event["event_id"] for event in initial_events} == {credit_id, risk_id}
    assert client.get("/api/recommendations").json()["total"] == 0
    initial_candidates = _candidates(client)
    assert initial_candidates[old_record.source_record_id]["candidate"]["status"] == "verified"
    initial_notices = client.get("/notifications").json()
    assert len(initial_notices) == 2
    cursor = initial_notices[-1]["id"]
    with registry.engine.connect() as conn:
        original_time = conn.exec_driver_sql(
            "SELECT processed_at FROM raw_records WHERE source_record_id=%s", (old_record.source_record_id,)
        ).scalar_one()

    if admin_kept:
        actor = uuid4()
        with registry.engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO recommendation_managers(id,name,token_hash,can_moderate) "
                "VALUES (%s,'Проверка','test-manager',true)", (actor,),
            )
            conn.exec_driver_sql("""
                INSERT INTO admin_reviews(id,actor_id,actor_name,target,revision,title,action,comment,outcome)
                VALUES (%s,%s,'Проверка',%s,1,'Банкротство','keep','Ручная проверка','keep')
            """, (uuid4(), actor, f"signal:{risk_id}"))
        plan = revalidate_history()
        assert plan["events_requiring_review"] == 1
        assert plan["actions"] == []
        assert client.get("/events").json() == initial_events
        return

    plan = revalidate_history()
    assert plan["applied"] == 0
    assert [(action["kind"], action["event_id"]) for action in plan["actions"]] == [("withdraw", risk_id)]
    assert client.get("/events").json() == initial_events
    assert _candidates(client) == initial_candidates
    assert client.get("/notifications", params={"after": cursor}).json() == []
    with pytest.raises(ValueError, match="План перепроверки изменился"):
        revalidate_history(apply_checksum="0" * 64)
    assert client.get("/events").json() == initial_events

    assert revalidate_history(apply_checksum=plan["checksum"])["applied"] == 1
    refresh_recommendations()
    remaining, = client.get("/events").json()
    assert remaining["event_id"] == credit_id
    assert remaining["risk_review"] == []
    assert not any(trigger["blocked"] for trigger in remaining["triggers"])
    card, = client.get("/api/recommendations").json()["items"]
    assert card["id"] == credit_id
    assert client.get(f"/api/events/{risk_id}").status_code == 404
    reviewed = _candidates(client)
    assert reviewed[old_record.source_record_id]["candidate"]["status"] == "unverified"
    assert reviewed[opportunity.source_record_id] == initial_candidates[opportunity.source_record_id]
    with registry.engine.connect() as conn:
        original_text, processed_at = conn.exec_driver_sql(
            "SELECT payload->>'text', processed_at FROM raw_records WHERE source_record_id=%s",
            (old_record.source_record_id,),
        ).one()
    assert (original_text, processed_at) == (quote, original_time)
    notice, = client.get("/notifications", params={"after": cursor}).json()
    assert notice["event_id"] == risk_id
    assert notice["kind"] != "published"

    next_plan = revalidate_history()
    assert next_plan["actions"] == []
    assert revalidate_history(apply_checksum=next_plan["checksum"])["applied"] == 0
    assert client.get("/notifications", params={"after": notice["id"]}).json() == []


def test_revalidation_applies_previously_rejected_late_cancellation(protocols, monkeypatch):
    final, cancellation = protocols
    fifth_scope = SCOPE.replace("Лот №4", "Лот №5")
    fifth = final.model_copy(update={
        "source_record_id": "final-five",
        "text": final.text.replace(SCOPE, fifth_scope),
        "metadata": {"protocol": {**final.metadata["protocol"], "protocol_number": "TEST-05"}},
    })
    monkeypatch.delenv("TENDER_LOCAL_ONLY", raising=False)
    monkeypatch.setattr(ml_integration, "classify_protocol", lambda text: (
        facts(lot="5", scope_evidence=fifth_scope) if fifth_scope in text else facts()
    ))
    assert process_queue(lambda: [final, fifth])["published"] == 2
    assert process_queue(lambda: [cancellation], lambda *_: Candidate(
        status="unverified", reason="Нет связи с опубликованным решением и ревизией события",
    ))["processed"] == 1

    client = TestClient(app)
    four = event_id_for(f"eis:{PURCHASE}:4")
    five = event_id_for(f"eis:{PURCHASE}:5")
    assert {event["event_id"] for event in client.get("/events").json()} == {four, five}
    cursor = client.get("/notifications").json()[-1]["id"]
    plan = revalidate_history()
    assert [(action["kind"], action["event_id"]) for action in plan["actions"]] == [("cancel", four)]
    assert _candidates(client)[cancellation.source_record_id]["candidate"]["status"] == "unverified"

    assert revalidate_history(apply_checksum=plan["checksum"])["applied"] == 1
    assert [event["event_id"] for event in client.get("/events").json()] == [five]
    reviewed = _candidates(client)[cancellation.source_record_id]
    assert reviewed["candidate"]["status"] == "cancelled"
    assert reviewed["candidate"]["evidence"] == cancellation.text
    notice, = client.get("/notifications", params={"after": cursor}).json()
    assert (notice["event_id"], notice["kind"], notice["revision"]) == (four, "cancelled", 2)

    replay = final.model_copy(update={"source_record_id": "final-replay"})
    assert process_queue(lambda: [replay])["published"] == 0
    assert revalidate_history()["actions"] == []
    assert [event["event_id"] for event in client.get("/events").json()] == [five]
    assert client.get("/notifications", params={"after": notice["id"]}).json() == []
