"""Verify that unsupported claims stop at the candidate stage."""
import json
from datetime import date
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from backend.models.contracts import RawDocument
from backend.processing import process_queue
from backend.repositories.registry import import_companies
from backend.signal_inputs import news_records, official_records
from ml.llm_adapter import ClassificationError
from ml.news_parser import NewsResult, parse_news
from shared.contracts import Company, RawRecord
from test_backend import isolated_db

INN = "6163219921"
NAME = "ООО Пример"


@pytest.fixture
def company_api(isolated_db):
    today = date.today()
    import_companies([Company(inn=INN, name=NAME, as_of=today)], control_dataset=True)
    with TestClient(app) as client:
        yield client, today.isoformat()


def news_input(action, day, *, document_id, stage="completed"):
    quote = f"{NAME}, ИНН {INN}, {day} {action}."
    article = RawDocument(document_id=document_id, text=quote,
                          source={"name": "Новости", "url": f"https://example.org/news/{document_id}"})
    model_event = {
        "event_type": "production_expansion", "stage": stage, "scope": "company",
        "company_role": "main_company", "company_name": NAME, "inn": INN, "event_date": day,
        "description": quote, "evidence": quote,
    }
    return article, model_event


def process_news(tmp_path, article, event):
    # Simulate the archived result of an earlier model run, so the queue must validate it again.
    result = NewsResult.model_validate_json(json.dumps({
        "document_id": article.document_id, "source": article.source.model_dump(mode="json"),
        "status": "extracted", "events": [event], "diagnostics": [],
    }))
    raw_path, result_path = tmp_path / "news.jsonl", tmp_path / "news-events.jsonl"
    raw_path.write_text(article.model_dump_json() + "\n", encoding="utf-8")
    result_path.write_text(result.model_dump_json() + "\n", encoding="utf-8")
    return process_queue(collect=lambda: news_records(raw_path, result_path))


@pytest.mark.parametrize("stage", ["completed", "in_progress"])
def test_model_cannot_confirm_negated_modernization(stage):
    article, event = news_input("не модернизировала производство", "2026-01-15",
                                document_id="negative", stage=stage)
    adapter = Mock()
    adapter.complete_json.return_value = json.dumps({"events": [event]})
    with pytest.raises(ClassificationError, match="отрицание действия"):
        parse_news(article, adapter=adapter)


@pytest.mark.parametrize("action, expected", [
    ("не модернизировала производство", "unverified"),
    ("сообщила, что производство не было модернизировано", "unverified"),
    ("не проводила модернизацию производства", "unverified"),
    ("модернизировала производство", "verified"),
    ("не только модернизировала производство, но и закупила новое оборудование", "verified"),
])
def test_archived_news_requires_affirmed_modernization(company_api, tmp_path, action, expected):
    api, day = company_api
    article, event = news_input(action, day, document_id="modernization")
    run = process_news(tmp_path, article, event)
    assert (run["state"], run["processed"], run["published"]) == ("finished", 1, int(expected == "verified"))

    outcome, = api.get("/candidates").json()
    assert outcome["candidate"]["status"] == expected
    events = api.get("/events").json()
    if expected == "unverified":
        assert events == []
        assert api.get("/notifications").json() == []
    else:
        published, = events
        assert published["inn"] == INN
        assert "production_modernization" in {
            rule_id for trigger in published["triggers"] for rule_id in trigger["matched_rule_ids"]
        }


@pytest.mark.parametrize("filing, active", [
    ("Заявление о банкротстве не подано.", False),
    ("Заявление о банкротстве будет подано после проверки.", False),
    ("Подано заявление о банкротстве. Заявление отозвано.", False),
    ("Подано заявление о банкротстве.", True),
    ("Заявление о банкротстве должника подано в суд.", True),
])
def test_bankruptcy_holds_credit_only_for_confirmed_filing(company_api, tmp_path, filing, active):
    api, day = company_api
    article, event = news_input("расширила производство", day, document_id="expansion")
    assert process_news(tmp_path, article, event)["published"] == 1
    opportunity, = api.get("/events").json()
    assert opportunity["risk_review"] == []

    quote = f"Должник: {NAME}, ИНН {INN}, {day}. {filing}"
    record = RawRecord(source="ЕФРСБ", source_url="https://fedresurs.ru/message/test",
                       source_record_id="bankruptcy", text=quote, metadata={
                           "document_type": "structured_signal", "signal": {
                               "kind": "bankruptcy_filing", "inn": INN, "company_name": NAME,
                               "event_date": day, "evidence": quote,
                           },
                       })
    path = tmp_path / "official.jsonl"
    path.write_text(record.model_dump_json() + "\n", encoding="utf-8")
    run = process_queue(collect=lambda: official_records(path))
    assert (run["state"], run["processed"], run["published"]) == ("finished", 1, int(active))
    candidate = next(row["candidate"] for row in api.get("/candidates").json()
                     if row["document_id"] == record.source_record_id)
    assert candidate["status"] == ("verified" if active else "unverified")

    events = api.get("/api/events", params={"inn": INN}).json()
    assert {row["event_type"] for row in events} == (
        {"production_expansion", "bankruptcy_filing"} if active else {"production_expansion"}
    )
    updated = next(row for row in events if row["event_id"] == opportunity["event_id"])
    credit, = [trigger for trigger in updated["triggers"] if trigger["credit"]]
    assert credit["blocked"] is active
    assert bool(updated["risk_review"]) is active
    assert len(api.get("/notifications").json()) == 1 + int(active)
