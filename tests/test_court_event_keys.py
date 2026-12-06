import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from backend import processing
from backend.database import events
from backend.main import app
from backend.models.contracts import Candidate
from backend.pipeline import event_id_for, run_once
from backend.processing import legacy_document, process_queue
from backend.repositories.registry import import_companies
from shared.contracts import Company, RawRecord
from test_backend import isolated_db


INN = "7700000009"
OTHER_INN = "7800000002"
DATE = "2025-07-21"
LEGACY_KEY = f"court:А40-289974/24-7-3314:{DATE}:{INN}"
CANONICAL_KEY = f"court:А40-289974/2024:{DATE}:{INN}"


def _record(label):
    return RawRecord(source="Арбитражный суд", source_url=f"https://kad.arbitr.ru/{label}.pdf",
                     source_record_id=label, text="Взыскать основной долг.")


def _candidate(key):
    _, _, date, inn = key.split(":")
    return Candidate(status="verified", event_key=key, event_type="court_enforcement",
                     reason="Решение проверено", description="Суд взыскал долг",
                     company_name="ООО Должник", inn=inn, event_date=date, evidence="Взыскать основной долг.")


def _import_debtors():
    import_companies([Company(inn=inn, name="ООО Должник", as_of="2026-12-05")
                      for inn in (INN, OTHER_INN)], control_dataset=True)


@pytest.mark.parametrize("isolated_db", ["0011"], indirect=True)
@pytest.mark.parametrize("has_publication", [False, True])
def test_legacy_court_key_survives_upgrade_and_new_source(isolated_db, monkeypatch, has_publication):
    _import_debtors()
    original, confirmation = _record("first"), _record("confirmed")
    with monkeypatch.context() as prior:
        prior.setattr(events, "_stored_court_key", lambda _conn, event_key: event_key)
        if not has_publication:
            prior.setattr(processing, "load_rules", lambda: [])
        assert process_queue(lambda: [original], lambda *_: _candidate(LEGACY_KEY))["published"] == has_publication

    client = TestClient(app)
    original_result, = client.get("/candidates").json()
    command.upgrade(Config("alembic.ini"), "head")
    processed = process_queue(lambda: [confirmation], lambda *_: _candidate(CANONICAL_KEY))
    assert (processed["processed"], processed["published"], processed["errors"]) == (
        1 if has_publication else 2, 0 if has_publication else 1, [],
    )
    notice, = client.get("/notifications").json()
    assert (notice["kind"], notice["event_id"]) == ("published", event_id_for(LEGACY_KEY))
    card, = client.get("/api/selection").json()
    assert card["event_id"] == notice["event_id"]
    assert {source["url"] for source in card["sources"]} == {str(original.source_url), str(confirmation.source_url)}
    by_document = {row["document_id"]: row for row in client.get("/candidates").json()}
    assert by_document["confirmed"]["outcome"] == "already_processed"
    if has_publication:
        assert by_document["first"] == original_result


def test_court_key_reverse_delivery_keeps_dates_and_debtors_distinct(isolated_db):
    _import_debtors()
    cases = {
        "confirmed": CANONICAL_KEY,
        "first": LEGACY_KEY,
        "other-decision": CANONICAL_KEY.replace(DATE, "2025-07-22"),
        "other-debtor": CANONICAL_KEY.replace(INN, OTHER_INN),
    }
    results = process_queue(lambda: map(_record, cases), lambda _, record: _candidate(cases[record.source_record_id]))
    assert (results["processed"], results["published"], results["errors"]) == (4, 3, [])
    client = TestClient(app)
    expected_ids = {event_id_for(cases[label]) for label in ("confirmed", "other-decision", "other-debtor")}
    assert {notice["event_id"] for notice in client.get("/notifications").json()} == expected_ids
    cards = {card["event_id"]: card for card in client.get("/api/selection").json()}
    assert set(cards) == expected_ids
    assert len(cards[event_id_for(CANONICAL_KEY)]["sources"]) == 2


def test_legacy_unqueued_result_supplies_published_identity(isolated_db, monkeypatch):
    _import_debtors()
    first = legacy_document(_record("first"))
    with monkeypatch.context() as prior:
        prior.setattr(events, "_stored_court_key", lambda _conn, event_key: event_key)
        assert run_once(collect=lambda: [first], extract=lambda _: _candidate(LEGACY_KEY)) == 1
    assert process_queue(lambda: [_record("confirmed")], lambda *_: _candidate(CANONICAL_KEY))["published"] == 0
    event, = TestClient(app).get("/events").json()
    assert event["event_id"] == event_id_for(LEGACY_KEY)
