from pathlib import Path

import requests
from bs4 import BeautifulSoup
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
    page.session_state["studio_view_mode"] = "Компактный список"
    page.query_params["selected"] = f"event:{card['event_id']}"
    page.run()
    assert not page.exception and not page.error
    assert page.session_state["studio_selected"] == f"event:{card['event_id']}"
    assert any(f"ИНН {DEBTOR_INN}" in entry.value and "Дата события 21.07.2026" in entry.value
               for entry in page.caption)
    markup = BeautifulSoup("".join(entry.value for entry in page.html), "html.parser")
    assert markup.select_one(".event-company").get_text(strip=True) == DEBTOR
    assert markup.select_one(".event-type").get_text(strip=True) == "Судебное взыскание"
    assert "задолженность в размере 1 000 рублей" in markup.select_one(".event-evidence blockquote").get_text()
    assert markup.select_one(".event-offer p").get_text() == risk["reason"]
    assert markup.select_one(".event-offer small").get_text() == "Риск-сигнал"
    assert all("Потребность в финансировании" not in entry.value for entry in page.caption)

    page.button(key="studio_open_source").click().run()
    assert not page.exception
    assert {"Решение", "Компания и реквизиты", "Дата решения"} <= {entry.value for entry in page.caption}
    markup = BeautifulSoup("".join(entry.value for entry in page.html), "html.parser")
    assert [quote.get_text() for quote in markup.select("blockquote.studio-quote")] == [
        item["quote"] for item in card["evidence"]
    ]
    assert any(link.proto.label == record.source and link.proto.url == source_url for link in page.get("link_button"))
