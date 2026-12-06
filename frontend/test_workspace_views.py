from bs4 import BeautifulSoup
from streamlit.testing.v1 import AppTest

from frontend import studio


def rendered(page):
    return BeautifulSoup("".join(item.value for item in page.html), "html.parser")


def test_analytics_counts_companies_and_card_recommendations_once():
    rows = [
        {"status": "ok", "inn": "9900000001", "event_type": "production_launch",
         "triggers": [{"product": "Кредит"}, {"product": "Кредит"}, {"product": "Гарантия"}]},
        {"status": "ok", "inn": "9900000001", "event_type": "funding_received", "triggers": []},
        {"status": "review", "triggers": []},
    ]
    page = AppTest.from_string(f"from frontend.studio import analytics\nanalytics({rows!r})").run()
    assert not page.exception
    markup = rendered(page)
    metrics = {entry.dt.text: entry.strong.text for entry in markup.select(".workspace-metrics > div")}
    assert metrics == {"Записи в ленте": "3", "Подтверждённые события": "2",
                       "Компании с ИНН": "1", "Карточки с рекомендацией": "1"}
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
    matched = {"event_id": "one", "inn": "9900000001", "company_name": "Компания",
               "event_type": "production_launch", "sources": [], "triggers": []}
    monkeypatch.setattr(studio, "load_candidates", lambda: [])
    monkeypatch.setattr(studio, "load_filter_options", lambda: {})
    monkeypatch.setattr(studio, "load_pipeline_status", lambda: None)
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
    page.pills(key="studio_status").set_value("archive").run()
    page.segmented_control(key="studio_nav").set_value("analytics").run()
    page.segmented_control(key="studio_nav").set_value("feed").run()
    assert page.pills(key="studio_status").value == "archive" and page.info
    page.button(key="studio_clear_filters").click().run()
    assert page.pills(key="studio_status").value == "all"
