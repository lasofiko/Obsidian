from datetime import date
from pathlib import Path
from unittest.mock import patch
import requests

from bs4 import BeautifulSoup
from streamlit.testing.v1 import AppTest

from frontend.data_provider import DataUnavailable, load_company, load_data, load_events
import pytest
from frontend.filters import select_data, select_clients


def test_selection():
    companies, events, triggers = load_data()
    result = select_data(companies, events, triggers, {})
    assert [len(result[k]) for k in ("segment", "companies", "sales", "risks")] == [18, 11, 10, 3]
    result = select_data(companies, events, triggers, {
        "region": ["Москва", "Московская область"],
        "signal_type": ["Риски"], "min_sources": 2,
        "start": date(2026, 11, 1), "end": date(2026, 11, 30),
    })
    assert result["segment"]
    assert result["signals"]
    assert all(row["region"] in ["Москва", "Московская область"]
               and row["source_count"] >= 2 and row["signal_type"] == "Риски"
               for row in result["signals"])
    assert not select_data(companies, events, triggers, {"search": "не существует"})["segment"]
    assert len(select_data(companies, events, triggers, {"search": companies[-1]["inn"]})["segment"]) == 1
    assert not select_data(companies, events, triggers, {"search": companies[-1]["inn"]})["signals"]


def test_unique_ids():
    companies, events, triggers = load_data()
    events[0]["sources"].append({"source_id": events[0]["sources"][0]["source_id"],
                                 "url": "https://example.test/repeated"})
    result = select_data(companies + companies[:1], events, triggers + triggers[:1], {})
    assert len(result["segment"]) == 18
    assert len(result["signals"]) == 13
    assert result["signals"][0]["source_count"] == 2


def test_constructor(monkeypatch):
    monkeypatch.setenv("FACTSCOPE_FRONTEND_MODE", "demo")
    page = AppTest.from_file("app.py").run()
    assert not page.exception and not page.expander
    page.button[0].click().run()
    assert not page.exception
    assert len(page.expander) == 2
    assert not page.metric and not page.tabs
    page.text_input(key="search").set_value("не существует").run()
    page.button[0].click().run()
    assert not page.expander
    assert any("Подходящих компаний" in x.value for x in page.info)
    page.button[1].click().run()
    assert page.text_input(key="search").value == ""


def sample_event():
    return {"event_id": "e1", "inn": "9900000001", "company_name": "Учебная компания",
            "event_type": "construction_tender_won", "description": "Учебный протокол",
            "verification_status": "verified", "sources": [{"name": "Тест", "url": "https://example.test/"}],
            "triggers": [{"type": "product", "product": "Кредит", "reason": "Победа", "rule_id": "r1"}]}


def test_grouping():
    event = sample_event()
    risk = {**event, "event_id": "risk", "triggers": [{"type": "risk", "reason": "Риск"}]}
    result = select_clients([event, {**event, "event_id": "e2"}, risk, event])
    assert len(result) == 1 and len(result[0]["events"]) == 2
    assert not select_clients([event], "unknown")
    assert not select_clients([event], event_type="other")


@pytest.mark.parametrize(("theme", "other_theme", "image_suffix"), [
    ("light", "dark", ""),
    ("dark", "light", "-night"),
])
def test_landing_opens_without_api(monkeypatch, theme, other_theme, image_suffix):
    monkeypatch.setenv("FACTSCOPE_FRONTEND_MODE", "api")
    with patch.object(requests.Session, "request") as request:
        page = AppTest.from_file("app.py")
        page.query_params["page"] = "home"
        if theme == "dark":
            page.query_params["theme"] = theme
        page.run()
        assert not page.exception and not page.error
        markup = BeautifulSoup("".join(element.value for element in page.html), "html.parser")
        assert markup.h1.get_text(" ", strip=True) == "Анализ бизнеса"
        assert markup.select_one(".studio-jump")["href"] == f"?page=recommendations&theme={theme}"
        first_link = markup.select_one(".landing-nav nav a")
        assert first_link.text == "Лента событий"
        assert first_link["href"] == f"?page=recommendations&theme={theme}"
        assert markup.select_one(".landing-actions a[href='#case']").text == "О проекте"
        assert markup.select_one(".landing-theme")["href"] == f"?page=home&theme={other_theme}"
        assert markup.select_one(".landing-theme")["aria-label"] == (
            "Включить светлую тему" if theme == "dark" else "Включить тёмную тему"
        )
        assert markup.select_one(".landing-caption, .district-counter") is None
        assert markup.select_one('.landing-scene source[media]')["srcset"].endswith(
            f"business-district-mobile{image_suffix}.webp")
        assert markup.select_one('.landing-sponsor img')["src"] == f"app/static/psb-{theme}.svg"
        assert markup.select_one('.landing-brand')["aria-label"] == "Команда Obsidian"
        for image in markup.select(".landing-scene img, .landing-scene source, .studio-story img, .landing-protocol img"):
            src = (image.get("src") or image["srcset"]).removeprefix("app/")
            assert src.endswith(image_suffix + ".webp")
            assert (Path(__file__).parent / src).is_file()
        request.assert_not_called()


def test_api_error(monkeypatch):
    monkeypatch.setenv("FACTSCOPE_FRONTEND_MODE", "api")
    with patch("frontend.data_provider.requests.get", side_effect=requests.ConnectionError):
        page = AppTest.from_file("app.py")
        page.query_params["page"] = "feed"
        page.run()
        assert not page.exception and not page.expander
        assert page.error


def test_api_success(monkeypatch):
    monkeypatch.setenv("FACTSCOPE_FRONTEND_MODE", "api")
    with patch("frontend.data_provider.requests.get") as get:
        def response(url, **kwargs):
            from unittest.mock import Mock
            result = Mock()
            if url.endswith("/api/data-status"):
                result.json.return_value = {"state": "current", "collected_documents": 1,
                                            "processed_documents": 1, "verified_events": 1,
                                            "pending_documents": 0, "last_run_finished_at": None,
                                            "last_successful_run_at": None}
                return result
            if url.endswith("/filters"):
                result.json.return_value = {"event_types": ["construction_tender_won"]}
            elif url.endswith(("/candidates", "/notifications")):
                result.json.return_value = []
            else:
                result.json.return_value = [
                    {**sample_event(), "evidence": [{"quote": "Фрагмент протокола", "source_url": "https://example.test/"}]}
                ]
            return result
        get.side_effect = response
        page = AppTest.from_file("app.py")
        page.query_params["page"] = "feed"
        page.run()
        page.button(key="studio_open_filters").click().run()
        next(button for button in page.button if button.label == "Применить").click().run()
        assert not page.exception and any(card.label == "Событие и доказательства" for card in page.expander)
        assert any(call.args[0].endswith("/api/selection") and call.kwargs["params"] == {}
                   for call in get.call_args_list)
        assert not page.warning
        assert any("ИНН 9900000001" in card.value for card in page.html)
        page.segmented_control(key="studio_nav").set_value("analytics").run()
        assert not page.exception
        assert page.query_params["page"] == "analytics"
        assert any(heading.value == "Аналитика" for heading in page.header)
        page.toggle(key="studio_dark").set_value(True).run()
        assert not page.exception
        assert page.query_params["theme"] == "dark"
        page.toggle(key="studio_dark").set_value(False).run()
        assert not page.exception
        assert page.query_params["theme"] == "light"
        get.reset_mock()
        page.button(key="studio_brand").click().run()
        assert not page.exception
        assert page.query_params.get("page", "home") == "home"
        get.assert_not_called()


def test_studio_event_picker_reaches_later_pages():
    page = AppTest.from_string("""
from frontend.studio import event_picker
import streamlit as st

rows = [
    {"id": f"event:{index}", "company_name": f"Компания {index}",
     "inn": "9900000001", "status": "ok", "event_type": "construction_tender_won"}
    for index in range(1, 15)
]
st.text(event_picker(rows)["id"])
""")
    page.query_params["selected"] = "event:14"
    page.run()
    assert not page.exception
    assert page.number_input[0].value == 3
    assert len(page.radio[0].options) == 2
    assert "ИНН 9900000001" in page.radio[0].options[0]
    assert "Подтверждено" in page.radio[0].options[0]
    assert page.text[0].value == "event:14"

    page.number_input[0].set_value(2).run()
    assert not page.exception
    assert len(page.radio[0].options) == 6
    assert page.text[0].value == "event:7"
    page.radio[0].set_value("event:12").run()
    assert not page.exception
    assert page.text[0].value == "event:12"


def test_demo_isolated():
    with patch("frontend.data_provider.requests.get") as get:
        events = load_events("demo")
        assert len(events) == 2
        assert all(not event["sources"] for event in events)
        get.assert_not_called()


def test_invalid_api_response():
    with patch("frontend.data_provider.requests.get") as get:
        get.return_value.json.return_value = {"invalid": True}
        with pytest.raises(DataUnavailable):
            load_events("api")


def test_company_registry():
    with patch("frontend.data_provider.requests.get") as get:
        response = get.return_value
        response.status_code = 200
        response.json.return_value = {"inn": "9900000001", "name": "Учебная компания", "region": "Москва", "as_of": "2026-11-01"}
        assert load_company("9900000001")["region"] == "Москва"
        response.status_code = 404
        assert load_company("9900000001") is None


def test_cancelled_card_disappears_from_applied_selection(monkeypatch):
    from frontend import notifications, studio

    current = [sample_event()]
    monkeypatch.setenv("FACTSCOPE_FRONTEND_MODE", "api")
    event_type = current[0]["event_type"]
    monkeypatch.setattr(studio, "load_filter_options", lambda: {"event_types": [event_type]})
    monkeypatch.setattr(studio, "pipeline_summary", lambda **_: None)
    monkeypatch.setattr(studio, "load_events", lambda *_: list(current))
    monkeypatch.setattr(notifications, "load_notifications", lambda _after: [])
    page = AppTest.from_file("app.py")
    page.query_params["page"] = "feed"
    page.run()
    page.text_input(key="studio_filter_search").set_value("Учебная").run()
    page.button(key="studio_open_filters").click().run()
    page.selectbox(key="studio_drawer_event_type").select(event_type)
    next(button for button in page.button if button.label == "Применить").click().run()
    applied_filters = {"search": "Учебная", "event_type": event_type}
    assert page.session_state["studio_applied_filters"] == applied_filters
    assert any("9900000001" in card.value for card in page.html)
    current.clear()
    page.run()
    assert not page.exception
    assert page.session_state["studio_applied_filters"] == applied_filters
    assert any("Подходящих событий нет" in notice.value for notice in page.info)
    assert not any("9900000001" in c.value for c in page.caption)
