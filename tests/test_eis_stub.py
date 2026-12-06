from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from backend.processing import process_queue
from backend.repositories.registry import import_companies
from collectors.tenders import collect_documents
from shared.contracts import Company, RawRecord
from tests.test_backend import isolated_db  # noqa: F401


@pytest.fixture
def offline_stub(monkeypatch):
    monkeypatch.setenv("TENDER_SOURCE", "eis_stub")
    monkeypatch.delenv("EIS_STUB_RECORDS_FILE", raising=False)
    access_network = Mock(side_effect=AssertionError("Режим заглушки не обращается в сеть"))
    monkeypatch.setattr("collectors.tenders.urlopen", access_network)
    return access_network


def test_stub_replays_real_records_with_source_and_metadata(offline_stub):
    original, = collect_documents()
    again, = collect_documents()

    assert original == again
    assert isinstance(original, RawRecord)
    assert original.source_url.host == "tender.lot-online.ru"
    assert original.metadata["protocol"]["purchase_number"] == "32616569648"
    assert "7103516368/710301001" in original.text
    offline_stub.assert_not_called()


def test_custom_stub_file_is_validated_before_any_record_is_returned(offline_stub, monkeypatch, tmp_path):
    record, = collect_documents()
    path = tmp_path / "protocols.jsonl"
    monkeypatch.setenv("EIS_STUB_RECORDS_FILE", str(path))
    path.write_text("\n" + record.model_dump_json() + "\n", encoding="utf-8")

    assert list(collect_documents()) == [record]
    with path.open("a", encoding="utf-8") as stream:
        stream.write("invalid JSON\n")
    with pytest.raises(OSError, match=r"protocols\.jsonl, строка 3"):
        next(collect_documents())

    offline_stub.assert_not_called()


def test_stub_runs_through_the_default_queue_and_publishes_once(offline_stub, isolated_db, monkeypatch):
    import_companies([Company(
        inn="7103516368", name="ООО «ЛЕГИОНЭНЕРГО»", as_of="2026-11-10",
    )], control_dataset=True)
    model = Mock(side_effect=AssertionError("Пример РАД разбирается без обращения к модели"))
    monkeypatch.setattr("backend.ml_integration.classify_protocol", model)

    monkeypatch.setenv("TENDER_LOCAL_ONLY", "1")
    first = process_queue(collect_documents)
    replay = process_queue(collect_documents)
    assert (first["processed"], first["published"], first["errors"]) == (1, 1, [])
    assert (replay["processed"], replay["published"], replay["errors"]) == (0, 0, [])

    api = TestClient(app)
    card, = api.get("/events").json()
    assert card["inn"] == "7103516368"
    assert card["triggers"][0]["rule_id"] == "tender_winner_credit"
    assert len(api.get("/notifications").json()) == 1
    offline_stub.assert_not_called()
    model.assert_not_called()
