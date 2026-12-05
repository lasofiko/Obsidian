import pytest
from fastapi.testclient import TestClient

from backend.main import app
from backend.pipeline import event_id_for
from backend.processing import process_queue
from backend.repositories.registry import import_companies
from ml.test_court_act import APPEAL
from shared.contracts import Company, RawRecord
from test_backend import isolated_db


DECISION = """АРБИТРАЖНЫЙ СУД
Именем Российской Федерации
РЕШЕНИЕ
20 февраля 2026 года Дело № А40-99999/25-4-7
РЕШИЛ:
Взыскать с ООО «Должник» (ИНН 7700000009) в пользу ООО «Кредитор»
основной долг в размере 1 000 рублей."""


@pytest.mark.parametrize("appeal_first", [False, True])
def test_confirming_appeal_keeps_one_current_debt_event_in_either_arrival_order(isolated_db, appeal_first):
    import_companies([Company(inn="7700000009", name="ООО «Должник»", as_of="2026-11-10")], control_dataset=True)
    records = [RawRecord(source="Арбитражный суд", source_url=f"https://kad.arbitr.ru/example/{name}.pdf",
                         source_record_id=name, text=body, metadata={"document_type": "court_act"})
               for name, body in [("decision", DECISION), ("appeal", APPEAL)]]
    if appeal_first:
        records.reverse()
    for record in records:
        result = process_queue(lambda: [record])
        assert (result["processed"], result["errors"]) == (1, [])
    replay = process_queue(lambda: records)
    assert (replay["processed"], replay["published"], replay["errors"]) == (0, 0, [])

    client = TestClient(app)
    event, = client.get("/events").json()
    assert event["event_id"] == event_id_for("court:А40-99999/2025:2026-02-20:7700000009")
    assert "Апелляция от 22.04.2026" in event["description"]
    card, = client.get("/api/selection").json()
    assert card["event_id"] == event["event_id"]
    assert len(card["evidence"]) == 4
    assert all(APPEAL[item["start"]:item["end"]] == item["quote"] for item in card["evidence"])
    notices = client.get("/notifications").json()
    assert all(notice["event_id"] == event["event_id"] for notice in notices)
    assert [notice["kind"] for notice in notices] == (["published"] if appeal_first else ["published", "updated"])
    outcomes = {row["document_id"]: row["outcome"] for row in client.get("/candidates").json()}
    assert outcomes == ({"decision": "stale", "appeal": "published"} if appeal_first
                        else {"decision": "published", "appeal": "updated"})
