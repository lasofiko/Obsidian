from bs4 import BeautifulSoup
from streamlit.testing.v1 import AppTest

from frontend import studio


def rendered(page):
    return BeautifulSoup("".join(item.value for item in page.html), "html.parser")


def test_analytics_counts_companies_and_card_recommendations_once():
    rows = [
        {"status": "ok", "inn": "9900000001", "event_type": "production_launch",
         "triggers": [{"product": "Кредит"}, {"product": "Кредит"}]},
        {"status": "ok", "inn": "9900000001", "event_type": "funding_received", "triggers": []},
        {"status": "review", "triggers": []},
    ]
    page = AppTest.from_string(f"from frontend.studio import analytics\nanalytics({rows!r})").run()
    assert not page.exception
    markup = rendered(page)
    metrics = {entry.dt.text: entry.strong.text for entry in markup.select(".workspace-metrics > div")}
    assert metrics == {"Записи в ленте": "3", "Подтверждённые события": "2",
                       "Компании с ИНН": "1", "Карточки с рекомендацией": "1"}
    products = [bar for bar in markup.select(".studio-bar-row") if bar.span.text == "Кредит"]
    assert len(products) == 1 and products[0].b.text == "1"


def test_selection_summary_tracks_status_and_empty_results(monkeypatch):
    matched = {"event_id": "e1", "inn": "9900000001", "company_name": "Компания",
               "event_type": "production_launch", "sources": [], "triggers": []}
    pending = {"document_id": "d1", "candidate": {"status": "unverified", "reason": "Нет ИНН"}}
    monkeypatch.setattr(studio, "load_filter_options", lambda: {})
    monkeypatch.setattr(studio, "load_candidates", lambda: [pending])
    monkeypatch.setattr(studio, "load_events", lambda *_: [matched])
    page = AppTest.from_string("from frontend.studio import show_page\nshow_page('selection', False, None)").run()
    assert not page.exception
    assert rendered(page).select_one(".selection-summary p").text == "Записей: 2 · Компаний с ИНН: 1"
    page.segmented_control(key="studio_status").set_value("review").run()
    assert rendered(page).select_one(".selection-summary p").text == "Записей: 1 · Компаний с ИНН: 0"
    page.segmented_control(key="studio_status").set_value("archive").run()
    assert not page.exception and page.info
    assert not rendered(page).select_one(".event-company")
