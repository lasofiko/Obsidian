"""Regression coverage for the boundary between the archive and the public feed."""
from fastapi.testclient import TestClient

from backend.main import app
from backend.pipeline import event_id_for
from backend.repositories import registry
from shared.contracts import Company
from test_backend import isolated_db
from test_recommendations import INN, NAME, OTHER, TODAY, _publish, record_and_candidate


def two_publications():
    registry.import_companies([Company(inn=inn, name=NAME, as_of=TODAY) for inn in (INN, OTHER)],
                              control_dataset=True)
    records = [record_and_candidate(inn, key=f"tender:{inn}") for inn in (INN, OTHER)]
    _publish(records)
    return [event_id_for(candidate.event_key) for _, candidate in records]


def test_malformed_stored_event_is_filtered_before_pagination(isolated_db):
    bad, good = two_publications()
    with registry.engine.begin() as conn:
        conn.exec_driver_sql("""
            UPDATE events SET created_at=now()+interval '1 minute',
                payload=jsonb_set(payload,'{company_name}','"«»"'::jsonb)
            WHERE event_id=%s
        """, (bad,))
    client = TestClient(app, raise_server_exceptions=False)
    assert [row["event_id"] for row in client.get("/api/events?limit=1").json()] == [good]
    assert client.get(f"/api/events/{bad}").status_code == 404
    assert [row["event_id"] for row in client.get("/api/selection").json()] == [good]
    stats = client.get("/api/stats").json()
    assert (stats["events"], stats["visible_events"]) == (2, 1)


def test_damaged_projection_does_not_expose_a_card_or_break_the_page(isolated_db):
    bad, good = two_publications()
    with registry.engine.begin() as conn:
        conn.exec_driver_sql("""
            UPDATE recommendation_events SET evidence='[]', summary=jsonb_set(summary,'{rule_windows}','42')
            WHERE event_id=%s
        """, (bad,))
    client = TestClient(app, raise_server_exceptions=False)
    page = client.get("/api/recommendations?limit=1")
    assert page.status_code == 200 and page.json()["total"] == 1
    assert page.json()["items"][0]["id"] == good
    assert client.get(f"/api/recommendations/{bad}").status_code == 404
    assert client.get("/api/recommendations?view=review").status_code == 401


def test_manual_approval_keeps_proof_and_signal_hold_pauses_the_offer(isolated_db):
    from uuid import uuid4

    from backend.processing import process_queue
    from backend.recommendation_managers import token_hash
    from backend.recommendation_projection import refresh_recommendations
    from backend.repositories.documents import requeue_unverified_document

    registry.import_companies([Company(inn=INN, name=NAME, as_of=TODAY)], control_dataset=True)
    raw, candidate = record_and_candidate()
    pending = candidate.model_copy(update={"status": "unverified", "reason": "Нужна сверка"})
    assert process_queue(lambda: [raw], lambda *_: pending)["published"] == 0
    token = "q" * 43
    with registry.engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO recommendation_managers (id,name,token_hash,can_moderate) VALUES (%s,%s,%s,true)",
            (uuid4(), "Проверка", token_hash(token)),
        )
    admin = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    waiting, = admin.get("/api/admin/reviews/queue").json()
    assert TestClient(app).get("/api/admin/quality").status_code == 401
    assert admin.get("/api/admin/quality").json()["waiting_for_review"] == 1
    with registry.engine.connect() as conn:
        raw_id = conn.exec_driver_sql("SELECT id FROM raw_records").scalar_one()
    assert requeue_unverified_document(raw_id)
    assert admin.post(f"/api/admin/candidates/{waiting['reference']}/review", json={
        "request_id": str(uuid4()), "processed_at": waiting["processed_at"],
        "action": "approve", "comment": "Обработка уже назначена",
    }).status_code == 409
    assert process_queue(lambda: [], lambda *_: pending)["processed"] == 1
    waiting, = admin.get("/api/admin/reviews/queue").json()
    response = admin.post(f"/api/admin/candidates/{waiting['reference']}/review", json={
        "request_id": str(uuid4()), "processed_at": waiting["processed_at"],
        "action": "approve", "comment": "Сверено с документом",
    })
    assert response.json() == {"outcome": "review_published"}
    refresh_recommendations()
    public = TestClient(app)
    card, = public.get("/api/recommendations").json()["items"]
    quality = admin.get("/api/admin/quality").json()
    assert quality["matched_verified_documents"] == quality["eligible_recommendations"] == 1
    assert quality["waiting_for_review"] == quality["unclassified_documents"] == 0
    details = public.get(f"/api/recommendations/{card['id']}").json()
    assert details["events"][0]["evidence"][0]["fragments"][0]["quote"] == candidate.evidence
    for action, expected in (("hold", 0), ("keep", 1)):
        response = admin.post(f"/api/admin/signals/{card['id']}/review", json={
            "request_id": str(uuid4()), "revision": candidate.revision,
            "action": action, "comment": "Решение проверяющего",
        })
        assert response.json() == {"outcome": action}
        assert public.get("/api/recommendations").json()["total"] == expected
        detail = public.get(f"/api/recommendations/{card['id']}").json()["events"][0]
        assert bool(detail["active_products"]) == bool(expected)


def test_unverified_document_can_run_again_after_registry_update(isolated_db):
    from backend.processing import process_queue
    from backend.recommendation_projection import refresh_recommendations
    from backend.repositories.documents import requeue_unverified_document

    registry.import_companies([Company(inn=OTHER, name=NAME, as_of=TODAY)], control_dataset=True)
    raw, candidate = record_and_candidate()
    assert process_queue(lambda: [raw], lambda *_: candidate)["published"] == 0
    client = TestClient(app)
    assert client.get("/api/events").json() == []
    archived, = client.get("/candidates").json()
    assert archived["candidate"]["event_type"] == candidate.event_type
    assert archived["candidate"]["reason"] == "ИНН не найден в реестре МСП"
    with registry.engine.connect() as conn:
        key = conn.exec_driver_sql("SELECT id FROM raw_records").scalar_one()
    registry.import_companies([Company(inn=INN, name=NAME, as_of=TODAY)], control_dataset=True)
    assert requeue_unverified_document(key)
    assert not requeue_unverified_document(key)
    assert process_queue(lambda: [], lambda *_: candidate)["published"] == 1
    assert process_queue(lambda: [raw], lambda *_: candidate)["published"] == 0
    refresh_recommendations()
    assert client.get("/api/recommendations").json()["total"] == 1
    assert not requeue_unverified_document(key)


def test_rebuild_refuses_role_mismatch_in_historical_proof(isolated_db):
    from backend.models.contracts import Candidate
    from backend.recommendation_projection import refresh_recommendations
    from ml.test_extractor import COMPANY, IDENTITY, PURCHASE, SCOPE, TEXT, WINNER
    from shared.contracts import LocatedEvidence, RawRecord

    registry.import_companies([Company(inn=INN, name=COMPANY, as_of=TODAY)], control_dataset=True)
    identity = f"{COMPANY}, ИНН {INN}"
    raw = RawRecord(source="Протокол", source_url="https://example.test/tender", source_record_id="legacy",
                    text=TEXT.replace(IDENTITY, f"Заказчик: {identity}."))
    candidate = Candidate(status="verified", event_key=f"eis:{PURCHASE}:4", inn=INN, company_name=COMPANY,
                          event_date=TODAY, event_type="construction_tender_won", reason="Старая проверка",
                          description=WINNER, evidence=WINNER, evidence_items=[
                              LocatedEvidence.from_text(kind, quote, raw.source_url, raw.text)
                              for kind, quote in [("decision", WINNER), ("identity", identity), ("scope", SCOPE)]
                          ])
    _publish([(raw, candidate)])
    client = TestClient(app)
    assert client.get("/api/stats").json()["events"] == 1
    assert client.get("/api/recommendations").json()["total"] == 0
    assert client.get(f"/api/recommendations/{event_id_for(candidate.event_key)}").status_code == 404
    assert refresh_recommendations() == 0
