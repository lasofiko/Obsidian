from pathlib import Path

import requests
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from backend.main import app
from backend.processing import process_queue
from backend.repositories.registry import import_companies
from shared.contracts import Company
from test_backend import isolated_db
from test_evidence_and_court import DEBTOR, DEBTOR_INN, court_record


def test_published_court_risk_shows_debtor_date_reason_and_original(isolated_db, monkeypatch):
    import_companies([Company(inn=DEBTOR_INN, name=DEBTOR, as_of="2026-12-05")], control_dataset=True)
    record = court_record()
    report = process_queue(lambda: [record])
    assert (report["published"], report["errors"]) == (1, [])
    client = TestClient(app)
    card, = client.get("/api/selection", params={"event_type": "court_enforcement"}).json()
    risk, = card["triggers"]
    assert (card["inn"], card["event_date"], risk["type"], risk["rule_id"]) == (
        DEBTOR_INN, "2026-07-21", "risk", "court_debt_review",
    )
    source_url = str(record.source_url)
    assert card["sources"] == [{"name": record.source, "url": source_url}]
    assert [item["kind"] for item in card["evidence"]] == ["decision", "identity", "date"]
    assert all(item["source_url"] == source_url and record.text[item["start"]:item["end"]] == item["quote"]
               for item in card["evidence"])

    def get(url, *, timeout, params=None):
        assert url.startswith("http://testserver/")
        return client.get(url, params=params)

    monkeypatch.setenv("API_URL", "http://testserver")
    monkeypatch.setenv("FACTSCOPE_FRONTEND_MODE", "api")
    monkeypatch.delenv("FACTSCOPE_DEMO_DATA", raising=False)
    monkeypatch.setattr(requests, "get", get)
    page = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "frontend" / "app.py"))
    page.query_params["page"] = "feed"
    page.run()
    assert not page.exception and not page.error
    assert page.session_state["studio_selected"] == f"event:{card['event_id']}"
    assert f"ИНН {DEBTOR_INN}" in [entry.value for entry in page.caption]
    assert "Дата события · 2026-07-21" in [entry.value for entry in page.caption]
    assert "Судебное взыскание" in [entry.value for entry in page.text]
    assert any("задолженность в размере 1 000 рублей" in entry.value for entry in page.html)
    assert any(risk["reason"] in entry.value for entry in page.html)
    assert any("<small>Риск-сигнал</small>" in entry.value for entry in page.html)
    assert all("Потребность в финансировании" not in entry.value for entry in page.caption)
    assert source_url in [link.proto.url for link in page.get("link_button")]

    page.button(key="studio_open_source").click().run()
    assert not page.exception
    assert {"Решение", "Компания и реквизиты", "Дата решения"} <= {entry.value for entry in page.caption}
    assert any(link.proto.label == "Открыть оригинал ↗" and link.proto.url == source_url
               for link in page.get("link_button"))
