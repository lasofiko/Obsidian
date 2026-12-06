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


def test_model_selects_part_of_saved_explanation_and_preserves_citations(monkeypatch):
    monkeypatch.setenv("ASSISTANT_LLM_ENABLED", "1")
    monkeypatch.setattr(assistant, "intent_model", assistant_llm.IntentModel())
    monkeypatch.setattr(assistant.recommendations, "recommendation_detail", lambda *a, **k: project())
    monkeypatch.setattr(assistant_llm, "model_from_environment", lambda **kw:
                        ChatCompletionsAdapter("https://api.deepseek.com", "test", "deepseek-flash"))
    answer_text = ("Предмет для обсуждения · Кредит на исполнение контракта. Сохранено решение комиссии.\n"
                   "Уточнить · Проверить срок контракта.")

    def complete(adapter, prompt, context):
        assert adapter.timeout == 6 and adapter.disable_thinking
        data = json.loads(context)
        assert data["тема"] == "почему сработало правило"
        assert data["фрагменты"]["2"] == answer_text
        assert "личная пометка" not in context and SOURCE not in context and QUOTE not in context
        return '{"sections":[2]}'

    monkeypatch.setattr(ChatCompletionsAdapter, "complete_json", complete)
    response = post("recommendation", "Почему сработал сигнал? личная пометка", reference=REFERENCE)
    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "card" and body["model_used"] is True
    assert body["model_summary"] == answer_text
    assert answer_text in body["answer"]
    assert body["citations"] == [{"quote": QUOTE, "source_url": SOURCE, "name": "ЕИС"}]


@pytest.mark.parametrize("model_output", [None, "{}", '{"answer":"Банк одобрил кредит."}'])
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


@pytest.mark.parametrize(("question", "expected"), [
    ("Кого взять в работу и почему?", "Кредит на исполнение контракта"),
    ("Какие компании взять в работу?", "Зафиксирован итог закупки."),
    ("Какие события у компаний?", "Зафиксирован итог закупки."),
    ("Какие источники подтверждают рекомендации?", "Подтверждения по верхним позициям"),
    ("Почему у компаний такой приоритет?", "Актуальность · 91 из 100"),
])
def test_overview_uses_only_ranked_companies_and_their_sources(monkeypatch, question, expected):
    profile = {"id": REFERENCE, "company_name": EVENT["company_name"], "company_id": EVENT["inn"],
               "score": 88, "factors": {"recency": {"value": 91}}}
    monkeypatch.setattr(assistant.recommendations, "list_recommendations", lambda *args: {
        "items": [profile], "updating": False,
    })
    detail = project()
    detail["events"].append({
        **detail["events"][0], "event_id": "2" * 64, "summary": {"description": "Событие другого лота."},
        "evidence": [{"url": "https://example.test/tender/2", "fragments": [{"quote": "Другой лот."}]}],
    })

    def load(event_id, *, limit):
        assert event_id == REFERENCE and limit == 1
        return detail

    monkeypatch.setattr(assistant.recommendations, "recommendation_detail", load)
    body = post("overview", question).json()
    assert body["mode"] == "card" and expected in body["answer"] and EVENT["inn"] in body["answer"]
    assert "Событие другого лота." not in body["answer"]
    assert body["citations"] == [{"quote": QUOTE, "source_url": SOURCE, "name": "ЕИС"}]


def test_overview_generic_and_risk_questions_do_not_use_the_ranked_list(monkeypatch):
    monkeypatch.setenv("ASSISTANT_LLM_ENABLED", "0")

    def unexpected(*args):
        pytest.fail("A ranking cannot answer unrelated or risk-specific questions")

    monkeypatch.setattr(assistant.recommendations, "list_recommendations", unexpected)
    generic = post("overview", "Почему кошки мурлычут?").json()
    assert generic["mode"] == "insufficient" and generic["citations"] == []
    risk = post("overview", "Какие риски необходимо учитывать?").json()
    assert risk["mode"] == "navigation" and "Риск-события" in risk["answer"] and risk["citations"] == []


def test_related_summary_cites_only_mentioned_events_within_limit(monkeypatch):
    detail = project()
    first = detail["events"][0]
    first["evidence"][0]["fragments"] += [{"quote": f"Фрагмент {i}"} for i in range(5)]
    related = {
        **first, "event_id": "2" * 64, "summary": {"description": "Началось исполнение контракта."},
        "evidence": [{"url": "https://example.test/tender/2", "fragments": [{"quote": "Исполнение начато."}]}],
    }
    hidden = {
        **related, "event_id": "3" * 64, "needs_review": True,
        "summary": {"description": "Событие требует проверки."},
        "evidence": [{"url": "https://example.test/tender/3", "fragments": [{"quote": "Нужна проверка."}]}],
    }
    detail["events"].extend([related, hidden])
    monkeypatch.setenv("ASSISTANT_LLM_ENABLED", "0")
    monkeypatch.setattr(assistant.recommendations, "recommendation_detail", lambda *args, **kwargs: detail)
    body = post("recommendation", "Что произошло?", reference=REFERENCE).json()
    assert "Началось исполнение контракта." in body["answer"] and "Событие требует проверки." not in body["answer"]
    assert len(body["citations"]) == 5
    assert [citation["quote"] for citation in body["citations"][:2]] == [QUOTE, "Исполнение начато."]
    assert all(citation["quote"] != "Нужна проверка." for citation in body["citations"])
