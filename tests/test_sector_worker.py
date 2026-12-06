import gzip
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from backend.processing import process_queue
from backend.repositories import sector
from backend.repositories.registry import import_companies
from ml.test_support_program import AMENDMENT, NOW, amendment, company, record
from shared.contracts import RawRecord
from test_backend import isolated_db


def test_archived_moscow_orders_on_real_registry_controls(isolated_db, monkeypatch):
    # The archived native PDF text and official card identifiers keep this
    # acceptance case reproducible after the live feed rolls past November.
    path = Path(__file__).parent / "fixtures" / "moscow-selection-2026-11.json.gz"
    with gzip.open(path, "rt", encoding="utf-8") as file:
        fixture = json.load(file)
    records = [RawRecord.model_validate(item) for item in fixture["records"]]
    original, = [r for r in records if r.source_record_id == "mos:order:352648220"]
    assert original.metadata["provenance"]["pdf_sha256"] == "55717342106ee9454f847241f4891729af33a7d8ea6ecc8f60668d63a8d37ff9"
    assert fixture["registry"]["archive_sha256"] == "5475528b139a4371b26026dd560425f6cb24c83335225b81719869a35075dce4"
    import_companies([r["company"] for r in fixture["registry"]["controls"].values()], control_dataset=True)
    monkeypatch.setattr(sector, "current_time", lambda: NOW)
    client = TestClient(app)
    assert process_queue(lambda: records)["published"] == 1
    order, = client.get("/api/sector-programs").json()
    assert (order["stage"], order["matched_count"]) == ("open", 1)
    assert [a["status"] for a in order["amendments"]] == ["no_change"]
    assert len(order["evidence"]) == 5
    assert all(original.text[e["start"]:e["end"]] == e["quote"] for e in order["evidence"])
    companies = f"/api/sector-programs/{order['program_id']}/companies"
    included, = client.get(companies, params={"inn": "5053056623"}).json()
    assert (included["registry_as_of"], included["main_okved"]) == ("2026-11-10", "28.22")
    assert client.get("/api/companies/9706008840").json()["main_okved"] == "11.01"
    assert client.get(companies, params={"inn": "9706008840"}).json() == []
    assert process_queue(lambda: records)["processed"] == 0
    cutoff = datetime.fromisoformat(order["closes_at"]) + timedelta(seconds=1)
    monkeypatch.setattr(sector, "current_time", lambda: cutoff)
    assert process_queue(lambda: [])["state"] == "finished"
    assert client.get(companies).json() == []
    assert [n["kind"] for n in client.get("/notifications").json()] == ["sector_opened", "sector_closed"]


def test_program_cohort_open_repeat_and_deadline(isolated_db, monkeypatch):
    clock = [NOW - timedelta(days=30)]
    monkeypatch.setattr(sector, "current_time", lambda: clock[0])
    target = company()
    import_companies([target, company(inn="6163219921", main_okved="11.01", additional_okveds=["28.41"])],
                     control_dataset=True)
    order = record().model_copy(update={"metadata": {"document_type": "support_program"}})
    client = TestClient(app)
    assert process_queue(lambda: [order])["processed"] == 1
    entry, = client.get("/api/sector-programs").json()
    assert (entry["stage"], entry["matched_count"]) == ("scheduled", 0)
    path = f"/api/sector-programs/{entry['program_id']}/companies"
    assert client.get(path).json() == client.get("/notifications").json() == []

    clock[0] = NOW
    assert process_queue(lambda: [order])["published"] == 1
    entry, = client.get("/api/sector-programs").json()
    assert (entry["stage"], entry["matched_count"]) == ("open", 1)
    assert all(order.text[p["start"]:p["end"]] == p["quote"] for p in entry["evidence"])
    row, = client.get(path).json()
    assert (row["inn"], row["main_okved"], row["registry_as_of"]) == (target.inn, "28.41", "2026-11-10")
    assert row["reason"] and row["checks"] and row["product"]
    assert client.get(path, params={"inn": target.inn}).json() == [row]
    assert client.get(path, params={"inn": "6163219921"}).json() == []
    assert client.get(path, params={"inn": "28.41"}).status_code == 422
    assert client.get(path, params={"offset": 1}).json() == []
    assert client.get("/api/sector-programs/unknown/companies").status_code == 404
    assert process_queue(lambda: [order.model_copy(update={"source_record_id": "mirror"})])["published"] == 0
    notice, = client.get("/notifications").json()
    assert notice["kind"] == "sector_opened"

    clock[0] = NOW + timedelta(days=14)
    assert client.get(path).json() == []
    assert client.get(path, params={"inn": target.inn}).json() == []
    assert process_queue(lambda: [])["state"] == "finished"
    closed, = client.get("/notifications", params={"after": notice["id"]}).json()
    assert (closed["event_id"], closed["kind"]) == (notice["event_id"], "sector_closed")
    process_queue(lambda: [order])
    assert client.get(path).json() == []
    assert client.get("/notifications", params={"after": closed["id"]}).json() == []


def test_changed_official_document_with_unclear_terms_retires_selection(isolated_db, monkeypatch):
    monkeypatch.setattr(sector, "current_time", lambda: NOW)
    import_companies([company()], control_dataset=True)
    order = record().model_copy(update={"metadata": {"document_type": "support_program"}})
    process_queue(lambda: [order])
    changed = order.model_copy(update={"text": "Отбор отменён. Объявление утратило силу."})
    assert process_queue(lambda: [changed])["processed"] == 1
    client = TestClient(app)
    entry, = client.get("/api/sector-programs").json()
    assert (entry["stage"], entry["matched_count"]) == ("closed", 0)
    assert [n["kind"] for n in client.get("/notifications").json()] == ["sector_opened", "sector_closed"]
    assert client.get("/candidates").json()[0]["candidate"]["status"] == "unverified"


@pytest.mark.parametrize("earlier", [True, False], ids=["amendment-arrived-first", "amendment-arrived-later"])
def test_official_amendment_with_new_unresolved_terms_blocks_stale_order(isolated_db, monkeypatch, earlier):
    monkeypatch.setattr(sector, "current_time", lambda: NOW)
    import_companies([company()], control_dataset=True)
    order = record().model_copy(update={"metadata": {"document_type": "support_program"}})
    change = amendment(AMENDMENT.replace("Пункт 1.4", "Пункт 1.1"))
    for raw in ([change, order] if earlier else [order, change]):
        assert process_queue(lambda: [raw])["state"] == "finished"
    process_queue(lambda: [order, change])
    client = TestClient(app)
    entry, = client.get("/api/sector-programs").json()
    assert entry["stage"] == "closed" and entry["matched_count"] == 0
    revision, = entry["amendments"]
    assert revision["status"] == "requires_review" and revision["source_url"] == str(change.source_url)
    kinds = [n["kind"] for n in client.get("/notifications").json()]
    assert kinds == ([] if earlier else ["sector_opened", "sector_closed"])
