import gzip
import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend.main import app
from backend.processing import process_queue
from backend.repositories.registry import import_companies
from shared.contracts import RawRecord
from test_backend import isolated_db


def test_treasury_originals_and_real_sme_debtor(isolated_db):
    with gzip.open(Path(__file__).parent / "fixtures" / "court-award-and-controls-2026-11.json.gz",
                   "rt", encoding="utf-8") as file:
        fixture = json.load(file)
    records = [RawRecord.model_validate(r) for r in fixture["records"]]
    original, = [r for r in records if r.source_record_id == "09aas:09ap-12757-2025"]
    import_companies(fixture["companies"], control_dataset=True)
    result = process_queue(lambda: records)
    assert (result["state"], result["processed"], result["published"]) == ("finished", 4, 1)
    client = TestClient(app)
    card, = client.get("/api/selection").json()
    assert (card["inn"], card["event_date"], card["triggers"][0]["rule_id"]) == (
        "7718811520", "2025-02-20", "court_debt_review")
    assert "22.04.2025" in card["description"]
    assert card["sources"][0]["url"] == str(original.source_url)
    assert all(original.text[e["start"]:e["end"]] == e["quote"] for e in card["evidence"])
    candidates = client.get("/candidates").json()
    assert len(candidates) == 4
    negatives = [r for r in candidates if r["document_id"] != original.source_record_id]
    assert len(negatives) == 3 and all(r["candidate"]["status"] == "unverified" for r in negatives)
    assert process_queue(lambda: records)["processed"] == 0
    assert [n["kind"] for n in client.get("/notifications").json()] == ["published"]
