from unittest.mock import Mock

import pytest
import requests
from bs4 import BeautifulSoup
from streamlit.testing.v1 import AppTest

from frontend import data_provider
from frontend.data_provider import DataUnavailable, load_company_contacts

INN = "6163219921"
OTHER = "7707083893"
SOURCE = "https://company.example/contacts?office=1&lang=ru"
CONTACTS = [
    {"channel": channel, "value": value, "source_url": SOURCE}
    for channel, value in [
        ("telegram", "https://t.me/company_news"),
        ("max", "https://max.ru/company_news"),
        ("vk", "https://vk.com/company_news"),
        ("email", "office+sales@company.example"),
    ]
]


def response(status="ok", contacts=CONTACTS, inn=INN, code=200):
    payload = {"inn": inn, "checked_at": "2026-12-06T08:24:00Z", "status": status, "contacts": contacts}
    return Mock(status_code=code, **{"json.return_value": payload})


def page():
    return AppTest.from_string(f"""
import streamlit as st
from frontend.company_contacts import company_contacts
company_contacts(st.session_state.get("inn", "{INN}"), "feed")
""").run()


def links(app):
    markup = BeautifulSoup("".join(block.value for block in app.html), "html.parser")
    return {link.get_text(): link["href"] for link in markup.select("a")}


def test_loads_only_on_click_keeps_contacts_by_inn_and_recovers_from_failure(monkeypatch):
    get = Mock(side_effect=[response(), requests.Timeout(), response("empty", [], OTHER)])
    monkeypatch.setattr(data_provider.requests, "get", get)
    monkeypatch.setenv("API_URL", "https://api.example/")
    app = page()
    get.assert_not_called()
    assert not app.exception and app.button[0].label == "Найти контакты"
    app.button[0].click().run()
    get.assert_called_once_with(f"https://api.example/api/companies/{INN}/contacts", params=None, timeout=22)
    assert not app.exception
    assert set(links(app).values()) == {SOURCE, "mailto:office+sales@company.example",
                                        *(entry["value"] for entry in CONTACTS[:3])}
    assert any("06.12.2026 в 11:24 МСК" in item.value for item in app.caption)
    app.run()
    assert get.call_count == 1
    app.text_input[0].set_value(" https://company.example ")
    app.button[0].click().run()
    assert get.call_args.kwargs["params"] == {"website": "https://company.example"}
    assert app.warning and SOURCE in links(app).values()
    assert any("из предыдущего поиска" in item.value for item in app.caption)
    app.session_state["inn"] = OTHER
    app.run()
    assert not links(app) and not app.warning and not app.text_input
    app.button[0].click().run()
    assert not links(app) and "Контакты не найдены" in app.info[0].value
    app.session_state["inn"] = INN
    app.run()
    assert SOURCE in links(app).values() and get.call_count == 3


def test_unconfirmed_site_can_be_replaced_and_partial_contacts_remain_visible(monkeypatch):
    get = Mock(side_effect=[response("unconfirmed", []), response("partial", CONTACTS[1:2])])
    monkeypatch.setattr(data_provider.requests, "get", get)
    app = page()
    app.button[0].click().run()
    assert not links(app) and "связать сайт с ИНН" in app.info[0].value
    app.text_input[0].set_value("company.example")
    app.button[0].click().run()
    assert not app.exception and not app.info
    assert get.call_args.kwargs["params"] == {"website": "company.example"}
    assert "Часть источников не удалось проверить" in app.warning[0].value
    assert set(links(app).values()) == {CONTACTS[1]["value"], SOURCE}


def test_site_adds_to_directory_results_and_duplicate_links_keep_site_attribution(monkeypatch):
    website = "https://company.example/about"
    extra = [dict(contact, source_url=website) for contact in CONTACTS[1:3]]
    get = Mock(side_effect=[response(contacts=CONTACTS[:2]), response(contacts=extra),
                            response("unconfirmed", [])])
    monkeypatch.setattr(data_provider.requests, "get", get)
    app = page()
    app.button[0].click().run()
    app.text_input[0].set_value(website)
    app.button[0].click().run()
    assert not app.exception
    assert set(links(app).values()) == {SOURCE, website, *(entry["value"] for entry in CONTACTS[:3])}
    markup = BeautifulSoup("".join(block.value for block in app.html), "html.parser")
    assert len(markup.select(".company-contacts a")) == 3
    assert markup.find("a", href=CONTACTS[1]["value"]).find_next("a", href=website)
    app.text_input[0].set_value("another.example")
    app.button[0].click().run()
    assert "связать сайт с ИНН" in app.info[0].value
    assert set(links(app).values()) == {SOURCE, *(entry["value"] for entry in CONTACTS[:2])}


@pytest.mark.parametrize(("reply", "message"), [
    (response(code=404), "не найдена в реестре"),
    (response(code=422), "Проверьте адрес"),
    (response(code=503), "Источник контактов недоступен"),
    (response(inn=OTHER), "не совпадает"),
    (response(contacts=[dict(CONTACTS[0], value="javascript:alert(1)")]), "Не удалось загрузить"),
])
def test_provider_rejects_unsuitable_or_unsafe_results(monkeypatch, reply, message):
    monkeypatch.setattr(data_provider.requests, "get", Mock(return_value=reply))
    with pytest.raises(DataUnavailable, match=message):
        load_company_contacts(INN)


def test_only_verified_events_offer_lookup():
    app = AppTest.from_string(f"""
from frontend.studio import details
for status in ("ok", "review", "archive", "scenario"):
    details(dict(inn="{INN}", status=status, evidence=[], sources=[], triggers=[]), key=status)
""").run()
    assert not app.exception
    assert [button.key for button in app.button if button.label == "Найти контакты"] == [f"contacts_ok_{INN}_find"]
