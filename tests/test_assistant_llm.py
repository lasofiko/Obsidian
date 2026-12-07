"""Exercise the assistant with a fake gateway response, not a live API key."""
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from fastapi import Response
from streamlit.testing.v1 import AppTest

from backend.api import assistant
from backend.assistant_llm import IntentModel
from shared.card_assistant import AssistantRequest


REFERENCE = "1" * 64
INN = "6163219921"
QUOTE = "Комиссия определила победителя."
URL = "https://example.test/protocol"


def detail(hold=False):
    return {"inn": INN, "company": {"name": "Тестовая компания"}, "hold": hold, "has_risk": hold,
            "events": [{"event_id": REFERENCE, "event_date": "2026-12-03", "risk": False,
                        "needs_review": False, "eligible": not hold, "active_products": ["contract_credit"],
                        "active_rules": ["tender_winner_credit"],
                        "summary": {"description": "Зафиксирована победа в закупке.", "triggers": [
                            {"type": "product", "rule_id": "tender_winner_credit", "product_id": "contract_credit",
                             "product": "Кредит на исполнение контракта", "reason": "Есть итоговый протокол."}]},
                        "evidence": [{"url": URL, "source_name": "ЕИС", "fragments": [{"quote": QUOTE}]}]}]}


def gateway_reply(content):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())


class AssistantLLMTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict("os.environ", {"ASSISTANT_LLM_ENABLED": "1", "LLM_BASE_URL": "https://example.test/v1",
                                         "LLM_API_KEY": "mock-key", "LLM_MODEL": "mock-model"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        router = patch.object(assistant, "intent_model", IntentModel())
        router.start()
        self.addCleanup(router.stop)

    def answer(self, question, *, hold=False):
        request = AssistantRequest(kind="recommendation", reference=REFERENCE, question=question)
        with patch.object(assistant.recommendations, "recommendation_detail", return_value=detail(hold)):
            return assistant.explain_card(request, Response(), manager=None)

    def test_public_production_assistant_never_uses_gateway(self):
        http_request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(mode="production")))
        with patch.object(assistant.recommendations, "recommendation_detail", return_value=detail()), \
                patch("ml.llm_adapter.urlopen") as gateway:
            for question in ("Почему рекомендована компания?", "Какой следующий шаг?"):
                with self.subTest(question=question):
                    request = AssistantRequest(kind="recommendation", reference=REFERENCE, question=question)
                    result = assistant.explain_card(request, Response(), manager=None, http_request=http_request)
                    self.assertFalse(result.model_used)
            gateway.assert_not_called()

    def test_model_understands_question_not_covered_by_keywords(self):
        with patch("ml.llm_adapter.urlopen", return_value=gateway_reply('{"intent":"reason"}')) as gateway:
            result = self.answer("Какой следующий шаг?")
        self.assertIn("Кредит на исполнение контракта", result.answer)
        self.assertTrue(result.model_dump().get("model_used"))
        self.assertEqual(result.citations[0].quote, QUOTE)
        request = gateway.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual(json.loads(payload["messages"][1]["content"])["question"], "Какой следующий шаг?")
        self.assertNotIn(INN, request.data.decode())
        self.assertNotIn(QUOTE, request.data.decode())

    def test_model_cannot_override_a_credit_hold(self):
        with patch("ml.llm_adapter.urlopen", return_value=gateway_reply('{"intent":"reason"}')):
            result = self.answer("Какой следующий шаг?", hold=True)
        self.assertIn("приостановлено", result.answer)
        self.assertTrue(result.model_dump().get("model_used"))
        self.assertNotIn("Кредит на исполнение контракта", result.answer)

    def test_invalid_model_output_keeps_deterministic_answer(self):
        with patch("ml.llm_adapter.urlopen", return_value=gateway_reply('{"intent":"reason","answer":"Ложный факт"}')) as gateway:
            result = self.answer("Почему предложен продукт?")
        gateway.assert_called_once()
        self.assertFalse(result.model_dump().get("model_used"))
        self.assertIn("Есть итоговый протокол.", result.answer)
        self.assertNotIn("Ложный факт", result.answer)

    def test_model_selects_verbatim_excerpt_without_replacing_verified_answer(self):
        expected = "Предмет для обсуждения · Кредит на исполнение контракта. Есть итоговый протокол."
        with patch("ml.llm_adapter.urlopen", return_value=gateway_reply('{"sections":[2]}')) as gateway:
            result = self.answer("Почему предложен продукт?")
        self.assertEqual(result.answer, f"Подтверждённое событие\n\n{expected}")
        self.assertEqual(result.model_summary, expected)
        self.assertTrue(result.model_used)
        self.assertEqual(result.citations[0].quote, QUOTE)
        gateway.assert_called_once()

    def test_model_cannot_add_a_credit_decision_or_use_unknown_sections(self):
        for reply in ({"answer": "Банк одобрил кредит."}, {"sections": [999]},
                      {"sections": [2, 2]}, {"sections": ["2"]}):
            with self.subTest(reply=reply):
                # Each response gets its own request budget.
                with patch.object(assistant, "intent_model", IntentModel()), \
                        patch("ml.llm_adapter.urlopen", return_value=gateway_reply(json.dumps(reply))):
                    result = self.answer("Почему предложен продукт?")
                self.assertIn("Предмет для обсуждения", result.answer)
                self.assertNotIn("одобрил", result.answer)
                self.assertIsNone(result.model_summary)
                self.assertFalse(result.model_used)
                self.assertEqual(result.citations[0].quote, QUOTE)

    def test_gateway_failure_keeps_deterministic_answer(self):
        with patch("ml.llm_adapter.urlopen", side_effect=OSError("timeout")) as gateway:
            result = self.answer("Почему предложен продукт?")
        gateway.assert_called_once()
        self.assertFalse(result.model_dump().get("model_used"))
        self.assertIn("Есть итоговый протокол.", result.answer)

    def test_question_about_another_inn_is_not_sent_to_gateway(self):
        with patch("ml.llm_adapter.urlopen") as gateway:
            result = self.answer("Что произошло у ИНН 7700000009?")
        self.assertEqual(result.mode, "insufficient")
        gateway.assert_not_called()

    def test_gateway_rate_limit_starts_cooldown_without_blocking_answer(self):
        error = HTTPError("https://example.test/v1/chat/completions", 429, "Limited", {"Retry-After": "60"}, None)
        with patch("ml.llm_adapter.urlopen", side_effect=error) as gateway:
            first = self.answer("Почему предложен продукт?")
            second = self.answer("Почему предложен продукт?")
        self.assertIn("Есть итоговый протокол.", first.answer)
        self.assertEqual(first, second)
        gateway.assert_called_once()

    def test_model_cannot_redirect_an_explicit_risk_question(self):
        with patch("ml.llm_adapter.urlopen", return_value=gateway_reply('{"intent":"reason"}')) as gateway:
            result = self.answer("Какие риски необходимо учитывать?", hold=True)
        gateway.assert_not_called()
        self.assertFalse(result.model_dump().get("model_used"))
        self.assertIn("приостановлено", result.answer)
        self.assertNotIn("Кредит на исполнение контракта", result.answer)

    def test_disabled_model_does_not_contact_gateway(self):
        with patch.dict("os.environ", {"ASSISTANT_LLM_ENABLED": "0"}), patch("ml.llm_adapter.urlopen") as gateway:
            result = self.answer("Почему предложен продукт?")
        self.assertFalse(result.model_used)
        self.assertIn("Есть итоговый протокол.", result.answer)
        gateway.assert_not_called()

    def test_model_routes_overview_using_current_ranked_companies(self):
        request = AssistantRequest(kind="overview", question="С кого начать сегодня?")
        page = {"items": [{"company_name": "Тестовая компания", "company_id": INN, "score": 88}], "updating": False}
        with patch.object(assistant.recommendations, "list_recommendations", return_value=page), \
                patch("ml.llm_adapter.urlopen", return_value=gateway_reply('{"intent":"overview"}')):
            result = assistant.explain_card(request, Response(), manager=None)
        self.assertTrue(result.model_used)
        self.assertIn("приоритет 88 из 100", result.answer)

    def test_model_routes_score_to_current_server_computation(self):
        score = {"score": 83, "factors": {"recency": {"value": 90}}}
        with patch.object(assistant.recommendations, "opportunity_score", return_value=score), \
                patch("ml.llm_adapter.urlopen", return_value=gateway_reply('{"intent":"score"}')):
            result = self.answer("Откуда такая позиция в списке?")
        self.assertTrue(result.model_used)
        self.assertIn("83 из 100", result.answer)
        self.assertIn("Актуальность · 90", result.answer)


class AssistantDisplayTests(unittest.TestCase):
    def test_model_usage_is_visible_without_claiming_generated_facts(self):
        page = AppTest.from_string('''
from frontend.factscope_ai import _message
_message({"role": "assistant", "text": "Проверенное объяснение", "id": 1, "model_used": True})
_message({"role": "assistant", "text": "Резервное объяснение", "id": 2, "model_used": False})
''').run()
        self.assertFalse(page.exception)
        self.assertIn("Вопрос распознан ИИ · ответ по данным FactScope", [item.value for item in page.caption])
        self.assertIn("Ответ по данным FactScope", [item.value for item in page.caption])

    def test_model_summary_is_separate_from_verified_answer(self):
        page = AppTest.from_string('''
from frontend.factscope_ai import _message
_message({"role": "assistant", "text": "Проверенное объяснение", "id": 1, "model_used": True,
          "model_summary": "Фрагмент проверенного ответа"})
''').run()
        self.assertFalse(page.exception)
        self.assertEqual([item.value for item in page.text], ["Проверенное объяснение", "Фрагмент проверенного ответа"])
        self.assertIn("Главное из проверенного ответа · выделено ИИ", [item.value for item in page.caption])
