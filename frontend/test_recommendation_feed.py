from streamlit.testing.v1 import AppTest

from frontend import factscope_ai, recommendation_feed, studio
from frontend.data_provider import DataUnavailable
from shared.card_assistant import Explanation

INN = "6163219921"
EVENT_ID = "c" * 64
QUOTE = "Решение подписал И. И. Иванов. <script>цитата</script>"
KEY = f"rec_company_{INN}"
TRIGGERS = ["tender_winner_credit", "store_opening", "secured_tender_win"]
EVENT = {"event_type": "construction_tender_won", "description": "Результат из контрольного протокола",
         "rule_ids": [TRIGGERS[0]], "status": "verified", "has_products": True, "has_evidence": True,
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
            items = [] if params.get("trigger_id") in TRIGGERS[1:] or params.get("search") else [
                {**self.item, "favorite": self.favorite}]
            return {"items": items,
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
            item = self.item
            proof = {"source_name": "ЕИС", "url": "https://example.test/protocol.pdf",
                     "fragments": [{"quote": QUOTE}], "structured": {"winner_inn": INN}}
            return {"company": {"name": "Сокр. компания", "full_name": "Полное юридическое наименование"},
                    "has_risk": item["has_risk"], "hold": item["hold"],
                    "events": [{"event_id": EVENT_ID, "summary": item["summary"], "eligible": item["eligible"],
                                "active_products": item["active_products"], "active_rules": item["active_rules"],
                                "amount": 1250000.50, "evidence": [proof] if item["summary"]["has_evidence"] else []}]}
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
    assert not {"Требуют проверки", "На проверке"}.intersection(page.pills(key="rec_view").options)
    assert "Риски" in page.pills(key="rec_view").options
    page.session_state["rec_view"] = "review"
    page.run()
    assert not page.exception and page.pills(key="rec_view").value == "recommended"
    assert not any(params and params.get("view") == "review" for _, _, params, _, _ in api.calls)
    assert [m.value for m in page.metric] == ["1", "0", "0"]
    assert any(card.label.startswith("Компания из теста") for card in page.expander)
    assert any('class="v5-card-title">Компания из теста<' in entry.value for entry in page.html)
    assert not any(path == f"/api/recommendations/{EVENT_ID}" for path, *_ in api.calls)
    page.button(key="rec_next").click().run()
    assert any(params and params.get("cursor") == "page2" for _, _, params, _, _ in api.calls)
    page.button(key="rec_pick_store_opening").click().run()
    assert not page.exception and any("Подходящих компаний нет" in item.value for item in page.info)
    assert any(params and params.get("trigger_id") == "store_opening" for _, _, params, _, _ in api.calls)
    page.button(key="rec_clear_featured").click().run()
    assert not page.exception and any(card.label.startswith("Компания из теста") for card in page.expander)
    page.text_input(key="rec_quick_search").set_value("Нет совпадений").run()
    assert any("По этим фильтрам компаний нет" in item.value for item in page.info)
    api.failure = True
    page.run()
    assert page.error and not any("компаний нет" in item.value.lower() for item in page.info)


def test_collapsed_card_uses_featured_or_selected_rule_title(monkeypatch):
    api = Api()
    other = {**EVENT["triggers"][0], "rule_id": TRIGGERS[2], "situation": "Обеспеченная победа"}
    api.item = {**ITEM, "featured_rule": TRIGGERS[2], "active_rules": [TRIGGERS[0], TRIGGERS[2]],
                "summary": {**EVENT, "triggers": [*EVENT["triggers"], other]}}
    page = setup(monkeypatch, api)
    assert not page.exception and any(card.label == "Компания из теста · Обеспеченная победа" for card in page.expander)
    page.button(key=f"rec_pick_{TRIGGERS[0]}").click().run()
    assert not page.exception and any(card.label == "Компания из теста · Победа в строительном тендере" for card in page.expander)


def test_expanded_card_quotes_copy_and_contextual_assistant(monkeypatch):
    received = []

    def answer(target, question, *, token=None):
        assert target == {"kind": "recommendation", "reference": EVENT_ID}
        received.append(question)
        return Explanation(answer="Рекомендация основана на протоколе.", mode="card", citations=[
            {"quote": "Фрагмент протокола", "source_url": "https://example.test/protocol.pdf", "name": "ЕИС"}
        ])

    monkeypatch.setattr(factscope_ai, "load_card_explanation", answer)
    page = setup(monkeypatch, Api())
    assert any('class="v5-product"' in item.value and "Кредит на исполнение контракта" in item.value
               for item in page.html)
    page.session_state[KEY] = True
    page.run()
    assert not page.exception
    assert any(c.value == INN for c in page.code)
    assert any("Полное юридическое наименование" in c.value for c in page.text)
    assert any(c.value == "Событие подтверждено" for c in page.caption)
    assert any("1\u00a0250\u00a0000,50\u00a0₽" in c.value for c in page.text)
    assert any("Решение подписал И. И. Иванов. &lt;script&gt;цитата&lt;/script&gt;" in h.value for h in page.html)
    assert any("Структурированное доказательство" in c.value for c in page.caption)
    assert any(link.proto.url == "https://example.test/protocol.pdf" for link in page.get("link_button"))
    page.button(key=f"{KEY}_ai").click().run()
    assert not page.exception and not page.chat_input
    assert any(f"ИНН {INN}" in t.value for t in page.text)
    page.button(key="factscope_ai_prompt_0").click().run()
    initial = "Почему мне рекомендована эта компания?"
    assert received == [initial] and not page.chat_input
    assert not page.exception and any("Рекомендация основана" in item.value for item in page.text)
    assert any(item.proto.url == "https://example.test/protocol.pdf" for item in page.get("link_button"))
    page.button(key="factscope_ai_other").click().run()
    assert received == [initial] and page.chat_input
    followup = "Какие риски нужно учесть?"
    page.chat_input(key=factscope_ai.COMPOSER).set_value(followup).run()
    assert not page.exception and received == [initial, followup]
    assert [item.name for item in page.chat_message] == ["user", "assistant", "user", "assistant"]
    page.button(key="factscope_ai_prompt_0").click().run()
    assert not page.exception and received == [initial, followup, initial] and not page.chat_input
    page.button(key="factscope_ai_reset").click().run()
    assert not page.exception and not page.chat_message and not page.chat_input
    page.session_state[KEY] = False
    page.run()
    assert not page.code


def test_risk_hold_does_not_show_an_active_product(monkeypatch):
    api = Api()
    api.item = {**ITEM, "hold": True, "has_risk": True}
    page = setup(monkeypatch, api)
    assert not page.exception and any("предложение приостановлено" in item.value for item in page.html)
    assert not any('class="v5-product"' in item.value and "Кредит на исполнение контракта" in item.value
               for item in page.html)
    page.session_state[KEY] = True
    page.run()
    assert not page.exception
    assert any("нет активной рекомендации" in item.value for item in page.caption)
    assert any(link.proto.url == "https://example.test/protocol.pdf" for link in page.get("link_button"))
    assert not any('class="v5-product"' in item.value and "Кредит на исполнение контракта" in item.value
               for item in page.html)


def test_assistant_keeps_dialogues_separate(monkeypatch):
    def answer(target, question, *, token=None):
        return Explanation(answer=question, mode="card")

    monkeypatch.setattr(factscope_ai, "load_card_explanation", answer)
    page = AppTest.from_string('''
import streamlit as st
from frontend.factscope_ai import agent_dialog

context = st.radio("Карточка", ["Обзор", "Первая компания", "Вторая компания"], key="test_context")
reference = {"Первая компания": "1" * 64, "Вторая компания": "2" * 64}.get(context)
agent_dialog({"company_name": context, "event_id": reference} if reference else None)
''').run()
    composer = factscope_ai.COMPOSER
    page.button(key="factscope_ai_other").click().run()
    page.chat_input(key=composer).set_value("Как пользоваться рекомендациями?").run()
    page.radio(key="test_context").set_value("Первая компания").run()
    assert not page.exception and not page.chat_message
    page.button(key="factscope_ai_other").click().run()
    page.chat_input(key=composer).set_value("Почему рекомендована первая компания?").run()
    page.radio(key="test_context").set_value("Вторая компания").run()
    assert not page.exception and not page.chat_message
    page.radio(key="test_context").set_value("Первая компания").run()
    assert page.chat_message[0].text[0].value == "Почему рекомендована первая компания?"
    page.button(key="factscope_ai_reset").click().run()
    assert not page.exception and not page.chat_message
    page.radio(key="test_context").set_value("Обзор").run()
    assert page.chat_message[0].text[0].value == "Как пользоваться рекомендациями?"


def test_products_require_current_rules_and_evidence(monkeypatch):
    api = Api()
    api.item = {**ITEM, "active_rules": []}
    page = setup(monkeypatch, api)
    assert not any('class="v5-product"' in item.value and "Кредит на исполнение контракта" in item.value
               for item in page.html)
    page.session_state[KEY] = True
    page.run()
    assert not page.exception and not any(item.value == "Проверочное основание" for item in page.text)

    api.item = {**ITEM, "summary": {**EVENT, "has_evidence": False}}
    page.run()
    assert not page.exception and not any('class="v5-product"' in item.value and "Кредит на исполнение контракта" in item.value
               for item in page.html)
    page.session_state[KEY] = False
    page.run()
    assert not page.exception and not any('class="v5-product"' in item.value and "Кредит на исполнение контракта" in item.value
               for item in page.html)


def test_logged_in_actions_are_sent_to_the_api(monkeypatch):
    api = Api()
    page = setup(monkeypatch, api)
    page.button(key="rec_profile").click().run()
    next(field for field in page.text_input if field.label == "Ключ менеджера").set_value("test-supplied-token")
    next(b for b in page.button if b.label == "Войти").click().run()
    assert not page.exception
    page.button(key=f"rec_action_{EVENT_ID}_favorite").click().run()
    assert not page.exception and page.button(key=f"rec_action_{EVENT_ID}_favorite").label == "Убрать из избранного"
    assert any(payload and payload.get("action") == "favorite" and token == "test-supplied-token"
               for _, _, _, payload, token in api.calls)
    page.button(key="rec_profile").click().run()
    next(b for b in page.button if b.label == "Сбросить" and "preferences" in b.key).click().run()
    assert any(path.endswith("/preferences") and method == "PUT" and payload == {}
               for path, method, _, payload, _ in api.calls)
