from unittest.mock import Mock

import requests
from streamlit.testing.v1 import AppTest

PROGRAM_ID = "test-program"
EVIDENCE = "Приём заявок на отбор для обрабатывающих предприятий."
REASON = "Регион регистрации и основной ОКВЭД совпали с предварительной подборкой."
CHECK = "Проверить участие в Московском инновационном кластере"


def _program(**changes):
    return {
        "program_id": PROGRAM_ID, "title": "Московский отбор", "source_name": "Приказ города Москвы",
        "source_url": "https://www.mos.ru/documents/order.pdf", "stage": "open",
        "opens_at": "2026-12-01T10:00:00+03:00", "closes_at": "2026-12-08T17:00:00+03:00",
        "matched_count": 1, "product": "Обсудить финансирование оборудования и развития",
        "evidence": [{"kind": "scope", "quote": EVIDENCE, "source_url": "https://www.mos.ru/documents/order.pdf"}],
    } | changes


def _company(**changes):
    return {
        "inn": "7700000009", "company_name": "ООО Производство", "main_okved": "28.41", "region": "Москва",
        "registry_as_of": "2026-11-10", "reason": REASON, "checks": [CHECK],
    } | changes


def _notice(notice_id, kind):
    return {"id": notice_id, "event_id": PROGRAM_ID, "kind": kind, "revision": 1,
            "payload": {"program_id": PROGRAM_ID, "title": "Московский отбор",
                        "reason": "Срок подачи заявок изменился"}}


class RadarApi:
    def __init__(self):
        self.programs = []
        self.companies = []
        self.notices = []
        self.after = []
        self.pagination = []

    def get(self, url, *, params=None, timeout):
        if url.endswith("/notifications"):
            self.after.append(params["after"])
            # Repeated rows exercise the frontend cursor and in-page deduplication.
            value = self.notices
        elif url.endswith("/api/sector-programs"):
            value = self.programs
        elif url.endswith(f"/api/sector-programs/{PROGRAM_ID}/companies"):
            self.pagination.append(params)
            if "inn" in params:
                value = [company for company in self.companies if company["inn"] == params["inn"]]
            else:
                begin = params["offset"]
                value = self.companies[begin:begin + params["limit"]]
        elif url.endswith("/api/pipeline/status"):
            value = None
        elif url.endswith("/filters"):
            value = {}
        else:
            value = []
        if isinstance(value, Exception):
            raise value
        return Mock(**{"json.return_value": value})


def _page(monkeypatch, api, location="sector"):
    monkeypatch.setenv("FACTSCOPE_FRONTEND_MODE", "api")
    monkeypatch.setattr("frontend.data_provider.requests.get", api.get)
    page = AppTest.from_file("app.py")
    page.query_params["page"] = location
    return page.run()


def test_radar_navigation_displays_program_and_company_evidence(monkeypatch):
    api = RadarApi()
    api.programs = [_program()]
    api.companies = [_company()]
    page = _page(monkeypatch, api, "feed")
    page.segmented_control(key="studio_nav").set_value("sector").run()
    assert not page.exception and not page.error
    assert page.query_params["page"] == "sector"
    assert page.title[0].value == "Отраслевой радар"
    assert page.header[0].value == "Московский отбор"
    assert any("01.12.2026 10:00 по 08.12.2026 17:00 мск" in x.value for x in page.caption)
    assert any("ИНН 7700000009 · Москва · Основной ОКВЭД 28.41" in x.value for x in page.caption)
    assert any("Снимок реестра от 10.11.2026" in x.value for x in page.caption)
    assert {EVIDENCE, REASON, CHECK} <= {x.value for x in page.text}
    assert api.pagination[-1] == {"limit": 8, "offset": 0}


def test_radar_live_updates_on_publication_and_revocation_without_duplicates(monkeypatch):
    api = RadarApi()
    page = _page(monkeypatch, api)
    assert not page.exception and "Проверенных отраслевых программ пока нет." in [x.value for x in page.info]
    assert api.after == [0]

    opened = _notice(4, "sector_opened")
    api.notices = [opened, opened]
    api.programs = [_program()]
    api.companies = [_company()]
    page.run()
    assert not page.exception
    assert api.after[-2:] == [0, 4]
    assert page.session_state["studio_notice_cursor"] == 4
    assert any("ИНН 7700000009" in x.value for x in page.caption)
    page.session_state["studio_notification_bell"] = True
    page.run()
    assert [button.label for button in page.button].count("Начался приём заявок · Московский отбор") == 1
    page.button(key="notification_unread_4").click().run()
    assert any("Срок подачи заявок изменился" in text.value for text in page.text)
    page.button(key="notification_open_program").click().run()
    assert not page.session_state["studio_notification_bell"]
    assert page.query_params["program"] == PROGRAM_ID

    closed = _notice(7, "sector_closed")
    api.notices = [opened, closed, closed]
    api.programs = [_program(stage="closed", matched_count=0, reason="Срок подачи заявок изменился")]
    company_requests = len(api.pagination)
    page.run()
    assert not page.exception
    assert api.after[-2:] == [4, 7]
    assert page.session_state["studio_notice_cursor"] == 7
    assert len(api.pagination) == company_requests
    assert not any("7700000009" in x.value for x in page.caption)
    page.session_state["studio_notification_bell"] = True
    page.run()
    assert [button.label for button in page.button].count("Подборка по программе снята · Московский отбор") == 1

    polls = len(api.after)
    page.run()
    assert len(api.after) == polls + 1 and api.after[-1] == 7
    assert [button.label for button in page.button].count("Подборка по программе снята · Московский отбор") == 1


def test_scheduled_program_and_unavailable_api_have_separate_messages(monkeypatch):
    api = RadarApi()
    api.programs = [_program(stage="scheduled", matched_count=0)]
    page = _page(monkeypatch, api)
    assert not page.exception and not api.pagination
    assert "Компании появятся после открытия приёма заявок." in [x.value for x in page.info]
    api.programs = requests.ConnectionError()
    api.notices = requests.ConnectionError()
    page.button(key="studio_refresh").click().run()
    assert not page.exception and page.error
    page.session_state["studio_notification_bell"] = True
    page.run()
    assert any("Автообновление недоступно" in x.value for x in page.caption)
    assert not page.header


def test_companies_page_uses_offset(monkeypatch):
    api = RadarApi()
    api.programs = [_program(matched_count=9)]
    api.companies = [_company(company_name=f"Компания {i}") for i in range(9)]
    page = _page(monkeypatch, api)
    page.number_input(key=f"sector_companies_page_{PROGRAM_ID}").set_value(2).run()
    assert not page.exception
    assert api.pagination[-1] == {"limit": 8, "offset": 8}
    assert "Компания 8" in [card.label for card in page.expander]
    assert "Компания 0" not in [card.label for card in page.expander]


def test_program_displays_amendment_with_official_link(monkeypatch):
    api = RadarApi()
    url = "https://www.mos.ru/documents/amendment.pdf"
    reason = "Поправка касается выездных проверок."
    api.programs = [_program(matched_count=0, amendments=[
        {"source_url": url, "title": "Поправка от 18 ноября", "status": "no_change", "reason": reason},
    ])]
    page = _page(monkeypatch, api)
    assert not page.exception and not page.error
    assert "Поправки к программе" in [x.value for x in page.subheader]
    assert "Проверенные условия отбора сохранены" in [x.value for x in page.caption]
    assert reason in [x.value for x in page.text]
    assert any(link.proto.url == url for link in page.get("link_button"))


def test_point_search_finds_company_beyond_first_page(monkeypatch):
    api = RadarApi()
    api.programs = [_program(matched_count=9)]
    api.companies = [_company(company_name=f"Компания {i}") for i in range(8)]
    api.companies.append(_company(inn="5053056623", company_name="Найденная компания"))
    page = _page(monkeypatch, api)
    key = f"sector_companies_inn_{PROGRAM_ID}"
    page.text_input(key=key).set_value("5053056623").run()
    assert not page.exception and not page.error
    assert api.pagination[-1] == {"inn": "5053056623"}
    assert "Найденная компания" in [card.label for card in page.expander]
    assert not page.number_input

    page.text_input(key=key).set_value("").run()
    assert api.pagination[-1] == {"limit": 8, "offset": 0}
    assert page.number_input(key=f"sector_companies_page_{PROGRAM_ID}")


def test_point_search_distinguishes_empty_result_from_incomplete_input(monkeypatch):
    api = RadarApi()
    api.programs = [_program()]
    api.companies = [_company()]
    page = _page(monkeypatch, api)
    key = f"sector_companies_inn_{PROGRAM_ID}"
    page.text_input(key=key).set_value("9706008840").run()
    assert api.pagination[-1] == {"inn": "9706008840"}
    assert "Компания с этим ИНН отсутствует в текущей подборке." in [x.value for x in page.info]
    assert not page.error

    request_count = len(api.pagination)
    page.text_input(key=key).set_value("9706").run()
    assert len(api.pagination) == request_count
    assert "Введите ИНН из 10 или 12 цифр." in [x.value for x in page.info]
