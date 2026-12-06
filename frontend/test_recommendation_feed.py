from streamlit.testing.v1 import AppTest

from frontend import factscope_ai, recommendation_feed, studio
from frontend.data_provider import DataUnavailable
from frontend.factscope_ai import QUESTIONS
from shared.card_assistant import Explanation

INN = "6163219921"
EVENT_ID = "c" * 64
KEY = f"rec_company_{INN}"
TRIGGERS = ["tender_winner_credit", "store_opening", "secured_tender_win"]
EVENT = {"event_type": "construction_tender_won", "description": "Результат из контрольного протокола",
         "rule_ids": [TRIGGERS[0]], "has_products": True, "has_evidence": True, "status": "verified",
         "triggers": [{"type": "product", "rule_id": TRIGGERS[0], "situation": "Победа в строительном тендере",
                       "product_id": "contract_credit", "product": "Кредит на исполнение контракта",
                       "reason": "Проверочное основание", "checks": ["Уточнить статус контракта"]}]}
ITEM = {"id": EVENT_ID, "company_id": INN, "company_name": "Компания из теста",
        "event_date": "2026-12-01", "has_risk": False, "hold": False, "matched": True, "eligible": True,
        "score": 84, "base_score": 76, "featured_bonus": 8, "active_rules": TRIGGERS[:1],
        "active_products": ["contract_credit"], "summary": EVENT}


class Api:
    favorite = False

    def __init__(self):
        self.calls = []
        self.failure = False
        self.item = ITEM

    def __call__(self, path, *, method="GET", params=None, payload=None, token=None):
        self.calls.append((path, method, params, payload, token))
        if path.endswith("/filters"):
            return {"triggers": {value: value for value in TRIGGERS}, "regions": ["Москва"]}
        if path.endswith("/triggers/featured"):
            return [{"rank": index + 1, "trigger_id": rule, "name": rule, "product": "Контроль",
                     "reason": "Экспертный приоритет", "companies": int(index == 0), "events": int(index == 0)}
                    for index, rule in enumerate(TRIGGERS)]
        if path == "/api/recommendations":
            if self.failure:
                raise DataUnavailable("Сервис рекомендаций недоступен.")
            return {"items": [] if params.get("trigger_id") in TRIGGERS[1:] else [{**self.item, "favorite": self.favorite}],
                    "total": 1, "next_cursor": None if params.get("cursor") else "page2"}
        if path.endswith("/interaction"):
            if payload["action"] == "favorite":
                self.favorite = payload["active"]
            return None
        if path.endswith("/impressions"):
            return None
        if path.endswith("/login"):
            return {"name": "Менеджер из теста", "preferences": {}}
        if path.endswith("/preferences"):
            return payload
        if path == f"/api/recommendations/{EVENT_ID}":
            proof = {"source_name": "ЕИС", "url": "https://example.test/protocol.pdf",
                     "fragments": [{"quote": "<script>цитата</script>"}], "structured": {"winner_inn": INN}}
            return {"company": {"name": "Сокр. компания", "full_name": "Полное юридическое наименование"},
                    "has_risk": self.item["has_risk"], "hold": self.item["hold"],
                    "events": [{"event_id": EVENT_ID, "summary": EVENT, "eligible": self.item["eligible"], "active_products": ["contract_credit"],
                                "evidence": [proof]}]}
        raise AssertionError(path)


def setup(monkeypatch, api):
    monkeypatch.setattr(recommendation_feed, "recommendation_api", api)
    monkeypatch.setattr(studio, "notification_panel", lambda: None)
    monkeypatch.setattr(studio, "pipeline_summary", lambda: None)
    monkeypatch.setenv("FACTSCOPE_FRONTEND_MODE", "api")
    return AppTest.from_file("app.py").run()


def test_default_feed_selection_pagination_and_error(monkeypatch):
    api = Api()
    page = setup(monkeypatch, api)
    assert not page.exception and any(title.value == "Рекомендации для вас" for title in page.title)
    assert any("Компаний 1" in caption.value for caption in page.caption)
    assert not any(button.key == "rec_pick_store_opening" for button in page.button)
    assert any("Компания из теста" in entry.value for entry in page.html)
    assert any("Проверочное основание" in entry.value for entry in page.html)
    assert not any(path == f"/api/recommendations/{EVENT_ID}" for path, *_ in api.calls)
    page.button(key="rec_next").click().run()
    assert any(params and params.get("cursor") == "page2" for _, _, params, _, _ in api.calls)
    page.button(key="rec_pick_tender_winner_credit").click().run()
    assert not page.exception and any(header.value == "tender_winner_credit" for header in page.header)
    assert not any(button.key == "rec_pick_tender_winner_credit" for button in page.button)
    assert any(params and params.get("trigger_id") == "tender_winner_credit" for _, _, params, _, _ in api.calls)
    page.button(key="rec_clear_featured").click().run()
    assert not page.exception and any("Компания из теста" in entry.value for entry in page.html)
    api.failure = True
    page.run()
    assert page.error and not any("Подходящих компаний нет" in item.value for item in page.info)


def test_expanded_card_quotes_copy_and_contextual_assistant(monkeypatch):
    def answer(target, question, *, token=None):
        assert target == {"kind": "recommendation", "reference": EVENT_ID}
        assert question == QUESTIONS[0]
        return Explanation(answer="Рекомендация основана на протоколе.", mode="card", citations=[
            {"quote": "Фрагмент протокола", "source_url": "https://example.test/protocol.pdf", "name": "ЕИС"}
        ])

    monkeypatch.setattr(factscope_ai, "load_card_explanation", answer)
    page = setup(monkeypatch, Api())
    page.session_state[KEY] = True
    page.run()
    assert not page.exception
    assert any(c.value == INN for c in page.code)
    assert any("Полное юридическое наименование" in c.value for c in page.text)
    assert any("&lt;script&gt;цитата&lt;/script&gt;" in h.value for h in page.html)
    assert any("Структурированное доказательство" in c.value for c in page.caption)
    assert any(link.proto.url == "https://example.test/protocol.pdf" for link in page.get("link_button"))
    page.button(key=f"{KEY}_ai").click().run()
    assert not page.exception and page.button(key="factscope_ai_send").disabled
    assert any(f"ИНН {INN}" in t.value for t in page.text)
    page.selectbox(key="factscope_ai_suggestions").set_value(QUESTIONS[0]).run()
    assert page.text_input(key="factscope_ai_question").value == QUESTIONS[0]
    page.button(key="factscope_ai_send").click().run()
    assert not page.exception and any("Рекомендация основана" in item.value for item in page.text)
    assert any(item.proto.url == "https://example.test/protocol.pdf" for item in page.get("link_button"))
    page.button(key="factscope_ai_close").click().run()
    assert not page.exception and not any(button.key == "factscope_ai_send" for button in page.button)
    page.session_state[KEY] = False
    page.run()
    assert not page.code


def test_risk_hold_does_not_show_an_active_product(monkeypatch):
    api = Api()
    api.item = {**ITEM, "eligible": False, "hold": True, "has_risk": True}
    page = setup(monkeypatch, api)
    assert not page.exception and any("предложение приостановлено" in warning.value for warning in page.warning)
    assert not any('class="v5-product"' in entry.value for entry in page.html)
    page.session_state[KEY] = True
    page.run()
    assert not page.exception
    assert any("нет активной рекомендации" in caption.value for caption in page.caption)
    assert any(link.proto.url == "https://example.test/protocol.pdf" for link in page.get("link_button"))
    assert not any(entry.value == "Кредит на исполнение контракта" for entry in page.text)


def test_logged_in_actions_are_sent_to_the_api(monkeypatch):
    api = Api()
    page = setup(monkeypatch, api)
    page.text_input[0].set_value("test-supplied-token")
    next(b for b in page.button if b.label == "Войти").click().run()
    assert not page.exception
    page.button(key=f"rec_action_{EVENT_ID}_favorite").click().run()
    assert not page.exception and page.button(key=f"rec_action_{EVENT_ID}_favorite").label == "Убрать из избранного"
    assert any(payload and payload.get("action") == "favorite" and token == "test-supplied-token"
               for _, _, _, payload, token in api.calls)
    page.button(key="rec_open_preferences").click().run()
    next(b for b in page.button if b.label == "Сбросить" and "preferences" in b.key).click().run()
    assert any(path.endswith("/preferences") and method == "PUT" and payload == {}
               for path, method, _, payload, _ in api.calls)
