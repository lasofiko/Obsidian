from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from backend import ml_integration
from backend.main import app
from backend.processing import process_queue
from backend.repositories import registry
from ml.llm_adapter import GatewayError
from ml.test_extractor import COMPANY, INN, PURCHASE, TEXT, facts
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
