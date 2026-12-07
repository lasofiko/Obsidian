from bs4 import BeautifulSoup
import pytest
from streamlit.testing.v1 import AppTest

from frontend import data_provider, recommendation_feed, studio, workspace_admin, workspace_catalog


def rendered(page):
    return BeautifulSoup("".join(item.value for item in page.html), "html.parser")


def test_analytics_counts_companies_and_card_recommendations_once():
    rows = [
        {"status": "ok", "inn": "9900000001", "event_type": "production_launch", "evidence": [{"quote": "Цитата"}],
         "triggers": [{"product": "Кредит"}, {"product": "Кредит"}, {"product": "Гарантия"}]},
        {"status": "ok", "inn": "9900000001", "event_type": "funding_received", "triggers": []},
        {"status": "review", "triggers": []},
    ]
    page = AppTest.from_string(f"from frontend.studio import analytics\nanalytics({rows!r})").run()
    assert not page.exception
    markup = rendered(page)
    metrics = {entry.dt.text: entry.strong.text for entry in markup.select(".workspace-metrics > div")}
    assert metrics == {"Записи в ленте": "3", "Подтверждённые события": "2",
                       "Компании с ИНН": "1", "Карточки с продуктовым правилом": "1"}
    def frequencies():
        return {bar.span.text: int(bar.b.text) for bar in rendered(page).select(".studio-bar-row")}

    assert page.selectbox(key="studio_analytics_group").value == "status"
    assert frequencies() == {"Подтверждено": 2, "Требует проверки": 1}
    page.selectbox(key="studio_analytics_group").set_value("product").run()
    assert frequencies() == {"Кредит": 1, "Гарантия": 1}
    assert "1 из 3" in page.caption[0].value
    page.selectbox(key="studio_analytics_group").set_value("region").run()
    assert not page.exception and page.info and not frequencies()
    page.selectbox(key="studio_analytics_group").set_value("event_type").run()
    assert frequencies() == {"Запуск производства": 1, "Получение финансирования": 1, "Тип не установлен": 1}


def test_analytics_grouping_keeps_every_known_industry():
    rows = [{"status": "ok", "triggers": [], "okved": str(code)} for code in range(10, 20)]
    rows.append({"status": "ok", "triggers": []})
    page = AppTest.from_string(f"from frontend.studio import analytics\nanalytics({rows!r})").run()
    page.selectbox(key="studio_analytics_group").set_value("okved").run()
    assert not page.exception and "10 из 11" in page.caption[0].value
    markup = rendered(page)
    assert len(markup.select(".studio-bar-row")) == 10
    assert page.expander[0].label.endswith("2")


def test_workspace_redirects_selection_links_and_keeps_feed_filters(monkeypatch):
    quote = "Судья И. И. Иванов постановил взыскать задолженность."
    source = {"name": "Картотека арбитражных дел", "url": "https://example.test/decision.pdf"}
    matched = {"event_id": "one", "inn": "9900000001", "company_name": "Компания",
               "event_type": "court_enforcement", "sources": [source], "triggers": [],
               "evidence": [{"quote": quote, "source_url": source["url"]}]}

    def unexpected_request(url, **_):
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setenv("FACTSCOPE_MODE", "local")
    monkeypatch.setattr(data_provider, "_api_get", unexpected_request)
    monkeypatch.setattr(studio, "load_filter_options", lambda: {})
    monkeypatch.setattr(studio, "pipeline_summary", lambda **_: None)
    monkeypatch.setattr(studio, "load_events", lambda *_: [matched])
    monkeypatch.setattr(studio, "notification_panel", lambda: None)
    page = AppTest.from_string("""
import streamlit as st
from frontend.studio import studio
studio(False, lambda: st.text("Поиск в реестре"))
""")
    page.query_params["page"] = "selection"
    page.query_params["selected"] = "event:one"
    page.run()
    assert not page.exception
    assert page.query_params["page"] == "feed"
    assert page.query_params["selected"] == "event:one"
    assert page.segmented_control(key="studio_nav").options == ["Рекомендации", "Лента", "Отраслевой радар", "Аналитика"]
    assert page.text[0].value == "Поиск в реестре"
    assert rendered(page).select_one(".event-company").text == "Компания"
    assert rendered(page).select_one(".event-evidence blockquote").text == quote
    assert rendered(page).select_one(".v5-product") is None
    page.button(key="v5_event_event:one_open_source").click().run()
    assert not page.exception and rendered(page).select_one(".studio-quote").text == quote
    assert any(link.proto.url == source["url"] for link in page.get("link_button"))
    page.text_input(key="studio_filter_search").set_value("Компания").run()
    page.segmented_control(key="studio_nav").set_value("analytics").run()
    page.segmented_control(key="studio_nav").set_value("feed").run()
    assert page.session_state["studio_applied_filters"] == {"search": "Компания"}
    assert page.pills(key="studio_status").options == ["Все события · 1", "Подтверждённые · 1"]
    page.button(key="studio_companies").click().run()
    assert not page.exception and any("Компаний с ИНН 1" in caption.value for caption in page.caption)
    page.segmented_control(key="studio_nav").set_value("feed").run()
    page.button(key="studio_clear_filters").click().run()
    assert "studio_applied_filters" not in page.session_state


def test_archive_materials_require_explicit_demo_mode(monkeypatch):
    source = {"name": "Источник", "url": "https://example.test/material"}
    observation = {"id": "test", "company_name": "Учебная компания", "kind": "news",
                   "event_type": "production_launch", "source": source, "evidence": "Учебная цитата"}
    monkeypatch.setattr(studio, "load_events", lambda *_: [])
    requests = []

    def load_demo(filters):
        requests.append(filters)
        return [observation]

    monkeypatch.setattr(studio, "load_demo_observations", load_demo)
    assert studio.load_rows({}, False) == [] and not requests
    rows = studio.load_rows({}, True)
    assert requests == [{}]
    assert [(row["id"], row["status"], row["triggers"]) for row in rows] == [("obs:test", "scenario", [])]


def test_factual_card_retains_product_match_without_showing_an_active_offer():
    row = {"status": "ok", "company_name": "Компания", "event_type": "production_launch",
           "evidence": [{"quote": "Компания запустила линию."}], "sources": [],
           "triggers": [{"type": "product", "rule_id": "production_credit", "product": "Кредит",
                         "reason": "Запуск новой линии", "situation": "Расширение производства"}]}
    page = AppTest.from_string(
        f"from frontend.studio import _event_card\n_event_card({row!r}, 'matched', expanded=True)"
    ).run()
    assert not page.exception
    markup = rendered(page)
    assert markup.select_one(".v5-product") is None
    assert markup.select_one(".event-offer small").text == "Продукт по правилу"
    assert markup.select_one(".event-offer h4").text == "Кредит"
    assert markup.select_one(".event-offer p").text == "Запуск новой линии"
    assert any("Расширение производства" == caption.value for caption in page.caption)


@pytest.mark.parametrize(("title", "expected"), [
    ('ооо "Северный Ветер"', "СВ"),
    ('АО «РЖД»', "Р"),
    ('ИП И. И. Иванов', "ИИ"),
])
def test_company_mark_uses_name_initials(title, expected):
    page = AppTest.from_string(
        f"from frontend.workspace_cards import workspace_summary\nworkspace_summary({title!r})"
    ).run()
    assert not page.exception
    mark = rendered(page).select_one(".v5-company-mark")
    assert mark.text == expected and mark["aria-hidden"] == "true"


def _workspace_app():
    return AppTest.from_string("""
from frontend.studio import studio
studio(False, lambda: None)
""")


def test_v5_catalog_uses_api_and_opens_rule_filter(monkeypatch):
    seen = []

    def api(path, **kwargs):
        if path == "/api/trigger-catalog":
            return {"rules": [
                {"id": "test-rule", "name": "Проверочный триггер", "type": "product", "product": "Кредит"},
                {"id": "risk", "name": "Риск-сигнал", "type": "risk"},
            ]}
        if path == "/api/recommendations/filters":
            return {"triggers": {"test-rule": "Проверочный триггер"}}
        if path == "/api/triggers/featured":
            return []
        if path == "/api/recommendations":
            seen.append(kwargs["params"])
            return {"total": 0, "items": [], "next_cursor": None}
        raise AssertionError(path)

    monkeypatch.setattr(studio, "notification_panel", lambda: None)
    monkeypatch.setattr(studio, "pipeline_summary", lambda **_: None)
    monkeypatch.setattr(workspace_catalog, "recommendation_api", api)
    monkeypatch.setattr(recommendation_feed, "recommendation_api", api)
    page = _workspace_app()
    page.query_params["page"] = "triggers"
    page.run()
    page.text_input(key="catalog_search").set_value("кредит").run()
    assert not page.exception and [heading.value for heading in page.subheader] == ["Проверочный триггер"]
    page.button(key="catalog_reset").click().run()
    assert [heading.value for heading in page.subheader] == ["Проверочный триггер", "Риск-сигнал"]
    page.button(key="catalog_pick_test-rule").click().run()
    assert not page.exception and page.query_params["page"] == "recommendations"
    assert seen[-1]["trigger_id"] == "test-rule"


def test_admin_uses_authenticated_api_for_queue_and_journal(monkeypatch):
    seen = []

    def api(path, token, **kwargs):
        seen.append((path, token))
        if path == "session":
            return {"name": "Проверяющий"}
        if path == "reviews/queue":
            return []
        if path == "reviews/journal":
            return [{"title": "ООО Пример", "actor_name": "Проверяющий", "outcome": "review_withdrawn",
                     "comment": "Протокол заменён", "created_at": "2026-12-06T09:00:00+00:00"}]
        raise AssertionError(path)

    monkeypatch.setattr(studio, "notification_panel", lambda: None)
    monkeypatch.setattr(workspace_admin, "admin_api", api)
    page = _workspace_app()
    page.query_params["page"] = "admin-queue"
    page.run()
    assert not page.exception and page.title[0].value == "Очередь проверки"
    assert not seen
    next(field for field in page.text_input if field.label == "Ключ администратора").set_value("admin-key")
    next(button for button in page.button if button.label == "Войти").click().run()
    assert ("reviews/queue", "admin-key") in seen
    page.segmented_control(key="studio_admin_nav").set_value("admin-log").run()
    assert not page.exception and page.title[0].value == "Журнал решений"
    assert [heading.value for heading in page.subheader] == ["ООО Пример"]
    assert ("reviews/journal", "admin-key") in seen


def test_admin_sends_revision_and_comment_to_api(monkeypatch):
    sent = []

    def api(path, token, *, payload):
        sent.append((path, token, payload))
        return {"outcome": "review_withdrawn"}

    monkeypatch.setattr(workspace_admin, "admin_api", api)
    page = AppTest.from_string(
        'from frontend.workspace_admin import _decision\n'
        '_decision("admin-key", "signals/current/review", {"revision": 3}, {"withdraw": "Снять сигнал"})'
    ).run()
    page.button[0].click().run()
    assert page.error and not sent
    page.text_area[0].set_value("Протокол заменён")
    page.button[0].click().run()
    path, token, values = sent[0]
    assert (path, token) == ("signals/current/review", "admin-key")
    assert values["revision"] == 3 and values["action"] == "withdraw"
    assert values["comment"] == "Протокол заменён" and values["request_id"]
