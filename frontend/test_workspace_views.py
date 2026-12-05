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


def test_selection_summary_tracks_status_and_empty_results(monkeypatch):
    matched = {"event_id": "e1", "inn": "9900000001", "company_name": "Компания",
               "event_type": "production_launch", "sources": [], "triggers": []}
    pending = {"document_id": "d1", "candidate": {"status": "unverified", "reason": "Нет ИНН"}}
    monkeypatch.setattr(studio, "load_filter_options", lambda: {})
    candidates = [pending]
    monkeypatch.setattr(studio, "load_candidates", lambda: candidates)
    monkeypatch.setattr(studio, "load_events", lambda *_: [matched])
    page = AppTest.from_string("from frontend.studio import show_page\nshow_page('selection', False, None)").run()
    assert not page.exception
    status = page.pills(key="studio_status")
    assert status.value == "all" and status.proto.required
    assert "Все события · 2" in status.options
    assert rendered(page).select_one(".selection-summary p").text == "Записей: 2 · Компаний с ИНН: 1"
    assert len(rendered(page).select(".selection-entry")) == 2
    assert "ИНН 9900000001" in rendered(page).select_one(".selection-entry").text
    assert not rendered(page).select_one(".event-company")
    page.button(key="studio_open_result_event:e1").click().run()
    assert rendered(page).select_one(".event-company").text == "Компания"
    page.button(key="studio_selection_back").click().run()
    assert len(rendered(page).select(".selection-entry")) == 2
    assert not rendered(page).select_one(".event-company")
    page.pills(key="studio_status").set_value("review").run()
    assert rendered(page).select_one(".selection-summary p").text == "Записей: 1 · Компаний с ИНН: 0"
    candidates.clear()
    page.run()
    status = page.pills(key="studio_status")
    assert status.value == "review" and "На проверке · 0" in status.options
    assert "Записей: 0" in rendered(page).select_one(".selection-summary p").text
    page.pills(key="studio_status").set_value("archive").run()
    assert not page.exception and page.info
    assert rendered(page).select_one(".selection-summary p").text == "Записей: 0 · Компаний с ИНН: 0"
    assert page.get("download_button")[0].disabled
    assert not rendered(page).select_one(".event-company")


def test_selection_last_page_and_export_include_every_match():
    rows = [{"id": f"event:{index}", "company_name": f"АО <{index}>", "inn": "0123456789",
             "status": "ok", "event_type": "production_launch", "sources": [], "triggers": []}
            for index in range(13)]
    source = f"""
import streamlit as st
from frontend.selection_results import selection_results
from frontend.studio import csv_bytes, label, BADGES

def export(rows):
    st.session_state["export"] = csv_bytes(rows)
    return st.session_state["export"]

selected = selection_results({rows!r}, csv_export=export, event_label=label, status_labels=BADGES)
if selected:
    st.text(selected["id"])
"""
    page = AppTest.from_string(source).run()
    assert not page.exception and not page.text
    assert len(rendered(page).select(".selection-entry")) == 10
    assert "Компаний с ИНН: 1" in rendered(page).select_one(".selection-summary p").text
    page.number_input[0].set_value(2).run()
    assert len(rendered(page).select(".selection-entry")) == 3
    assert "АО <12>" in rendered(page).select(".selection-entry")[-1].text
    csv_data = page.session_state["export"].decode("utf-8-sig")
    assert len(csv_data.splitlines()) == 14 and "АО <0>" in csv_data and "АО <12>" in csv_data
    page.button(key="studio_open_result_event:12").click().run()
    assert page.text[0].value == "event:12"
    page.button(key="studio_selection_back").click().run()
    assert page.number_input[0].value == 2 and not page.text


def test_workspace_remembers_status_and_registry_independently_of_events(monkeypatch):
    matched = {"event_id": "one", "inn": "9900000001", "company_name": "Компания",
               "event_type": "production_launch", "sources": [], "triggers": []}
    monkeypatch.setattr(studio, "load_candidates", lambda: [])
    monkeypatch.setattr(studio, "load_filter_options", lambda: {})
    monkeypatch.setattr(studio, "load_pipeline_status", lambda: None)
    monkeypatch.setattr(studio, "load_events", lambda *_: [matched])
    page = AppTest.from_string("""
import streamlit as st
from frontend.studio import studio
studio(False, lambda: st.text("Поиск в реестре"))
""")
    page.query_params["page"] = "feed"
    page.run()
    page.pills(key="studio_status").set_value("archive").run()
    page.segmented_control(key="studio_nav").set_value("analytics").run()
    page.segmented_control(key="studio_nav").set_value("feed").run()
    assert page.pills(key="studio_status").value == "archive" and page.info
    page.button(key="studio_clear_filters").click().run()
    assert page.pills(key="studio_status").value == "all"
    page.segmented_control(key="studio_nav").set_value("selection").run()

    def unexpected_call(*args):
        raise AssertionError("Registry mode should only contact the registry")

    for name in ("load_candidates", "load_filter_options", "load_events"):
        monkeypatch.setattr(studio, name, unexpected_call)
    page.segmented_control(key="studio_selection_mode").set_value("Реестр МСП").run()
    assert not page.exception and page.text[0].value == "Поиск в реестре"
