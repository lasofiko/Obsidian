import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from backend.api import assistant
from backend import assistant_llm
from backend.main import app
from ml.llm_adapter import ChatCompletionsAdapter, ClassificationError

REFERENCE = "1" * 64
SOURCE = "https://example.test/tender/1"
QUOTE = "Победителем признано указанное в протоколе юрлицо."
EVENT = {"event_id": REFERENCE, "inn": "6163219921", "company_name": "Компания из теста",
         "description": "Зафиксирован итог закупки.", "event_date": "2026-12-03",
         "sources": [{"url": SOURCE, "name": "ЕИС"}],
         "evidence": [{"quote": QUOTE, "source_url": SOURCE}],
         "triggers": [{"type": "product", "rule_id": "tender_winner_credit", "product": "Кредит на исполнение контракта",
                       "reason": "Сохранено решение комиссии.", "checks": ["Проверить срок контракта."],
                       "product_id": "contract_credit"}]}


def post(kind, question, **kwargs):
    return TestClient(app).post("/api/assistant/explain", json={"kind": kind, "question": question, **kwargs})


def project():
    return {"inn": EVENT["inn"], "company": {"name": EVENT["company_name"]}, "hold": False, "has_risk": False,
            "events": [{"event_id": REFERENCE, "event_date": EVENT["event_date"], "risk": False, "needs_review": False,
                        "eligible": True, "active_products": ["contract_credit"], "active_rules": ["tender_winner_credit"], "summary": EVENT,
                        "evidence": [{"url": SOURCE, "source_name": "ЕИС", "fragments": [{"quote": QUOTE}]}]}]}


def test_reads_current_event_and_uses_original_source(monkeypatch):
    def load(*, event_id):
        assert event_id == REFERENCE
        return [EVENT]

    monkeypatch.setattr(assistant, "select_events", load)
    monkeypatch.setattr(assistant.recommendations, "recommendation_detail", lambda *a, **k: None)
    answer = post("event", "Где доказательство?", reference=REFERENCE)
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store"
    assert answer.json()["citations"] == [{"quote": QUOTE, "source_url": SOURCE, "name": "ЕИС"}]


def test_model_explains_the_saved_event_and_preserves_citations(monkeypatch):
    monkeypatch.setenv("ASSISTANT_LLM_ENABLED", "1")
    monkeypatch.setattr(assistant, "intent_model", assistant_llm.IntentModel())
    monkeypatch.setattr(assistant.recommendations, "recommendation_detail", lambda *a, **k: project())
    monkeypatch.setattr(assistant_llm, "model_from_environment", lambda **kw:
                        ChatCompletionsAdapter("https://api.deepseek.com", "test", "deepseek-flash"))
    answer_text = "Комиссия объявила победителя. С ним можно обсудить кредит на исполнение контракта."

    def complete(adapter, prompt, context):
        assert adapter.timeout == 6 and adapter.disable_thinking
        data = json.loads(context)
        assert data["тема"] == "почему сработало правило"
        assert "Кредит на исполнение контракта" in data["проверенный ответ"]
        assert data["доказательства"] == [QUOTE]
        assert "личная пометка" not in context and SOURCE not in context
        return json.dumps({"answer": answer_text})

    monkeypatch.setattr(ChatCompletionsAdapter, "complete_json", complete)
    response = post("recommendation", "Почему сработал сигнал? личная пометка", reference=REFERENCE)
    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "card" and body["model_used"] is True
    assert body["model_summary"] == answer_text
    assert "Сохранено решение комиссии." in body["answer"]
    assert body["citations"] == [{"quote": QUOTE, "source_url": SOURCE, "name": "ЕИС"}]


@pytest.mark.parametrize("model_output", [None, "{}", '{"answer":"Выдан кредит на 800000 рублей"}'])
def test_bad_model_answer_returns_the_saved_explanation(monkeypatch, model_output):
    monkeypatch.setenv("ASSISTANT_LLM_ENABLED", "1")
    monkeypatch.setattr(assistant, "intent_model", assistant_llm.IntentModel())
    monkeypatch.setattr(assistant.recommendations, "recommendation_detail", lambda *a, **k: project())
    monkeypatch.setattr(assistant_llm, "model_from_environment", lambda **kw:
                        ChatCompletionsAdapter("https://api.deepseek.com", "test", "deepseek-flash"))

    def complete(*args):
        if model_output is None:
            raise ClassificationError("Шлюз недоступен")
        return model_output

    monkeypatch.setattr(ChatCompletionsAdapter, "complete_json", complete)
    answer = post("recommendation", "Почему сработал сигнал?", reference=REFERENCE).json()
    assert "Кредит на исполнение контракта" in answer["answer"]
    assert answer["citations"][0]["quote"] == QUOTE
    assert answer["model_summary"] is None and answer["model_used"] is False


def test_recommendation_uses_active_products_and_server_score(monkeypatch):
    monkeypatch.setattr(assistant.recommendations, "recommendation_detail", lambda *a, **k: project())
    monkeypatch.setattr(assistant.recommendations, "opportunity_score", lambda *a: {
        "score": 88, "factors": {"recency": {"value": 91}}, "featured_bonus": 8})
    reason = post("recommendation", "Почему мне подходит банковский продукт?", reference=REFERENCE).json()
    assert "Кредит на исполнение контракта" in reason["answer"] and "Проверить срок" in reason["answer"]
    score = post("recommendation", "Объясни причины высокого приоритета", reference=REFERENCE).json()
    assert "88 из 100" in score["answer"] and "Актуальность · 91" in score["answer"]


def test_expired_review_and_missing_explanations(monkeypatch):
    detail = project()
    detail["events"][0]["eligible"] = False
    monkeypatch.setattr(assistant.recommendations, "recommendation_detail", lambda *a, **k: detail)
    expired = post("recommendation", "Какие продукты подходят?", reference=REFERENCE).json()
    assert "не входит в активную" in expired["answer"]
    assert "Кредит на исполнение" not in expired["answer"]
    detail["events"] = []
    assert post("recommendation", "Почему?", reference=REFERENCE).status_code == 404


def test_diagnostic_reports_contradiction_and_rechecks_quote(monkeypatch):
    def stored(*, reference, document_id, source_name):
        assert (reference, document_id, source_name) == (REFERENCE, "d1", "ЕИС")
        return [{"source": {"url": SOURCE, "name": source_name}, "outcome": "winner_conflict",
                 "document_text": QUOTE, "candidate": {"status": "verified", "reason": "Версии указывают разных победителей.",
                                                       "evidence": "Другая строка, отсутствующая в документе."}}]
    monkeypatch.setattr(assistant, "list_candidates", stored)
    body = post("candidate", "Есть ли противоречия?", reference=REFERENCE, document_id="d1", source_name="ЕИС").json()
    assert "Версии указывают разных победителей." in body["answer"]
    assert "противоречие" in body["answer"] and body["citations"] == []
    assert post("candidate", "Где цитата?", reference=REFERENCE, document_id="d1").status_code == 422


def test_foreign_inn_and_unknown_questions_do_not_generate_claims(monkeypatch):
    monkeypatch.setattr(assistant.recommendations, "recommendation_detail", lambda *a, **k: project())
    foreign = post("recommendation", "Какие продукты подходят ИНН 7700000009?", reference=REFERENCE).json()
    unknown = post("recommendation", "Расскажи погоду за окном", reference=REFERENCE).json()
    assert foreign["mode"] == unknown["mode"] == "insufficient"
    assert foreign["citations"] == unknown["citations"] == []


def test_overview_working_without_model_or_database_for_navigation(monkeypatch):
    def offline(*args, **kwargs):
        raise OperationalError("read", {}, RuntimeError("offline"))

    monkeypatch.setattr(assistant.recommendations, "list_recommendations", offline)
    assert post("overview", "Как пользоваться рекомендациями?").json()["mode"] == "navigation"
    assert post("overview", "Какие компании наиболее перспективны сегодня?").status_code == 503
    assert post("overview", " ").status_code == 422
    assert post("event", "Почему?", reference="not-an-id").status_code == 422
