"""Read-only assistant regressions, runnable without a database or HTTP client."""
import unittest
from unittest.mock import patch

from fastapi import Response
from pydantic import ValidationError

from backend.api import assistant
from backend.card_assistant import explain, projected_card
from frontend.factscope_ai import _target
from shared.card_assistant import AssistantRequest


class AssistantLogicTests(unittest.TestCase):
    def setUp(self):
        self.trigger = {"type": "product", "rule_id": "old_rule", "matched_rule_ids": ["old_rule", "new_rule"],
                        "product_id": "credit", "product": "Кредит", "reason": "Причина старого правила."}
        self.card = {"inn": "6163219921", "status": "Подтверждённое событие", "eligible": True,
                     "evidence": [{"quote": "Протокол комиссии", "source_url": "https://example.test/doc"}],
                     "triggers": [self.trigger], "active_products": ["credit"], "active_rules": ["old_rule"]}

    def test_expired_rule_reason_is_not_presented_as_current(self):
        result = explain({**self.card, "active_rules": ["new_rule"]}, "Почему предложен продукт?")
        self.assertNotIn(self.trigger["reason"], result.answer)
        self.assertIn("Кредит", result.answer)

    def test_current_rule_preserves_recorded_reason_and_quote(self):
        result = explain(self.card, "Почему предложен продукт?")
        self.assertIn(self.trigger["reason"], result.answer)
        self.assertEqual(result.citations[0].quote, "Протокол комиссии")

    def test_hold_is_explained_without_proposing_a_product(self):
        result = explain({**self.card, "eligible": False, "hold": True}, "Почему предложен продукт?")
        self.assertIn("приостановлено", result.answer)
        self.assertNotIn("Предмет для обсуждения", result.answer)

    def test_unknown_company_cannot_answer_question_about_specific_inn(self):
        result = explain({"diagnostic": True, "status": "Требует проверки", "description": "Документ"},
                         "Что произошло у ИНН 7700000009?")
        self.assertEqual(result.mode, "insufficient")
        self.assertEqual(result.citations, [])

    def test_projection_preserves_active_rule_ids(self):
        event = {"summary": {}, "event_date": None, "needs_review": False, "eligible": True,
                 "evidence": [], "active_products": ["credit"], "active_rules": ["new_rule"]}
        detail = {"inn": self.card["inn"], "hold": False, "has_risk": False}
        self.assertEqual(projected_card(detail, event)["active_rules"], ["new_rule"])

    def test_overview_with_specific_inn_does_not_read_unrelated_companies(self):
        response = Response()
        request = AssistantRequest(kind="overview", question="Какие перспективы у ИНН 7700000009?")
        with patch.object(assistant.recommendations, "list_recommendations") as load:
            result = assistant.explain_card(request, response, manager={"id": "test"})
        load.assert_not_called()
        self.assertEqual(result.mode, "insufficient")
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")

    def test_request_cannot_supply_facts(self):
        with self.assertRaises(ValidationError):
            AssistantRequest.model_validate({"kind": "event", "reference": "1" * 64,
                                             "question": "Почему?", "card": self.card})

    def test_incomplete_candidate_target_is_not_sent(self):
        self.assertIsNone(_target({"candidate_reference": "1" * 64, "company_name": "Компания"}))
