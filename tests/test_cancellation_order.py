from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from backend import ml_integration
from backend.main import app
from backend.pipeline import event_id_for
from backend.processing import process_queue
from tests.test_backend import expire_queue_retries
from backend.repositories import registry
from ml.llm_adapter import GatewayError
from ml.test_extractor import COMPANY, INN, PURCHASE, SCOPE, TEXT, facts
from shared.contracts import Company, RawRecord
from test_backend import isolated_db


@pytest.fixture
def protocols(isolated_db):
    registry.import_companies([Company(inn=INN, name=COMPANY, as_of="2026-12-04")], control_dataset=True)
    protocol = dict(purchase_number=PURCHASE, protocol_number="TEST-01", kind="final", representation="pdf")
    final = RawRecord(
        source="ЕИС", source_url="https://zakupki.gov.ru/example/final", source_record_id="final",
        text=TEXT, published_at="2026-12-03T09:00:00+03:00", metadata={"protocol": protocol},
    )
    cancellation = RawRecord(
        source="ЕИС", source_url="https://zakupki.gov.ru/example/cancellation", source_record_id="cancellation",
        text=f"Комиссия решила отменить итоговый протокол № TEST-01 закупки № {PURCHASE} по лоту №4.",
        published_at="2026-12-04T09:00:00+03:00",
        metadata={"protocol": {**protocol, "kind": "cancellation", "protocol_number": "TEST-02"}},
    )
    return final, cancellation


@pytest.mark.parametrize("order", ["cancellation_first", "same_batch", "llm_waiting"])
def test_arrived_cancellation_blocks_publication(protocols, monkeypatch, order):
    final, cancellation = protocols
    client = TestClient(app)
    monkeypatch.delenv("TENDER_LOCAL_ONLY", raising=False)
    classify = Mock(return_value=facts())
    monkeypatch.setattr(ml_integration, "classify_protocol", classify)

    if order == "same_batch":
        records, processed = [final, cancellation], 2
    else:
        if order == "llm_waiting":
            classify.side_effect = GatewayError(429, "test rate limit")
            result = process_queue(lambda: [final, cancellation])
            assert result["state"] == "error"
            classify.side_effect = None
            expire_queue_retries()
            records = []
        else:
            result = process_queue(lambda: [cancellation])
            assert result["state"] == "finished"
            records = [final]
        assert result["processed"] == 1
        assert client.get("/events").json() == []
        assert client.get("/notifications").json() == []
        processed = 1

    result = process_queue(lambda: records)
    assert (result["state"], result["processed"], result["published"]) == ("finished", processed, 0)
    assert client.get("/api/stats").json()["pending"] == 0
    assert client.get("/events").json() == []
    assert client.get("/notifications").json() == []
    decisions = {row["document_id"]: row for row in client.get("/candidates").json()}
    assert decisions["final"]["outcome"] == "stale"
    assert decisions["cancellation"]["outcome"] == "cancelled"
    assert decisions["cancellation"]["candidate"]["revision"] == 2

    replay = final.model_copy(update={"source_record_id": "replay"})
    assert process_queue(lambda: [replay])["published"] == 0
    assert client.get("/events").json() == []
    assert client.get("/notifications").json() == []


@pytest.mark.parametrize("difference", ["wrong_lot", "wrong_protocol", "older", "untrusted_source"])
def test_unrelated_cancellation_allows_publication(protocols, monkeypatch, difference):
    final, cancellation = protocols
    monkeypatch.delenv("TENDER_LOCAL_ONLY", raising=False)
    monkeypatch.setattr(ml_integration, "classify_protocol", lambda _: facts())
    changes = {
        "wrong_lot": {"text": cancellation.text.replace("лоту №4", "лоту №5")},
        "wrong_protocol": {"text": cancellation.text.replace("TEST-01", "TEST-03")},
        "older": {"published_at": final.published_at},
        "untrusted_source": {"source_url": "https://example.org/cancellation"},
    }
    cancellation = RawRecord.model_validate({**cancellation.model_dump(), **changes[difference]})

    result = process_queue(lambda: [final, cancellation])
    assert (result["state"], result["processed"], result["published"]) == ("finished", 2, 1)
    client = TestClient(app)
    assert len(client.get("/events").json()) == 1
    assert [row["kind"] for row in client.get("/notifications").json()] == ["published"]


@pytest.mark.parametrize("with_mirror", [False, True])
def test_late_cancellation_with_two_active_lots(protocols, monkeypatch, with_mirror):
    final, cancellation = protocols
    lot_five_scope = SCOPE.replace("Лот №4", "Лот №5")
    lot_five = final.model_copy(update={
        "source_record_id": "final-five",
        "text": final.text.replace(SCOPE, lot_five_scope),
        "metadata": {"protocol": {**final.metadata["protocol"], "protocol_number": "TEST-05"}},
    })
    records = [final, lot_five]
    if with_mirror:
        # A mirror may spell the same protocol number with different case.
        records.append(final.model_copy(update={
            "source_record_id": "final-mirror",
            "metadata": {"protocol": {**final.metadata["protocol"], "protocol_number": "test-01"}},
        }))

    def classify(text):
        return facts(lot="5", scope_evidence=lot_five_scope) if lot_five_scope in text else facts()

    monkeypatch.delenv("TENDER_LOCAL_ONLY", raising=False)
    monkeypatch.setattr(ml_integration, "classify_protocol", classify)
    four = event_id_for(f"eis:{PURCHASE}:4")
    five = event_id_for(f"eis:{PURCHASE}:5")
    client = TestClient(app)
    initial = process_queue(lambda: records)
    assert (initial["state"], initial["published"]) == ("finished", 2)
    assert {event["event_id"] for event in client.get("/events").json()} == {four, five}

    ambiguous = cancellation.model_copy(update={
        "source_record_id": "ambiguous-cancellation",
        "text": cancellation.text + "\n" + cancellation.text.replace("TEST-01", "TEST-05").replace("№4", "№5"),
    })
    rejected = process_queue(lambda: [ambiguous])
    assert (rejected["state"], rejected["published"]) == ("finished", 0)
    assert {event["event_id"] for event in client.get("/events").json()} == {four, five}
    decisions = {row["document_id"]: row for row in client.get("/candidates").json()}
    assert decisions["ambiguous-cancellation"]["outcome"] == "unverified"
    initial_notices = client.get("/notifications").json()
    assert [(row["event_id"], row["kind"]) for row in initial_notices] == [(four, "published"), (five, "published")]

    result = process_queue(lambda: [cancellation])
    assert (result["state"], result["processed"], result["published"]) == ("finished", 1, 0)
    assert [event["event_id"] for event in client.get("/events").json()] == [five]
    assert client.get(f"/api/events/{four}").status_code == 404
    decisions = {row["document_id"]: row for row in client.get("/candidates").json()}
    assert decisions["cancellation"]["outcome"] == "cancelled"
    assert decisions["cancellation"]["candidate"]["revision"] == 2
    assert decisions["cancellation"]["candidate"]["evidence"] == cancellation.text
    notice, = client.get("/notifications", params={"after": initial_notices[-1]["id"]}).json()
    assert (notice["event_id"], notice["kind"], notice["revision"]) == (four, "cancelled", 2)

    # Exact replay is ignored and a newly delivered copy of the old final is stale.
    replay = final.model_copy(update={"source_record_id": "final-replay"})
    assert process_queue(lambda: [cancellation, replay])["published"] == 0
    assert [event["event_id"] for event in client.get("/events").json()] == [five]
    assert client.get("/notifications", params={"after": notice["id"]}).json() == []
