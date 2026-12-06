"""Контракт API и разбор страниц на фиксированных ответах без доступа в сеть."""
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from backend.api import mvp
from backend.main import app
from collectors import company_contacts as lookup
from shared.company_contacts import CompanyContact, CompanyContacts, social_link
from shared.contracts import Company

INN = "7103516368"
OGRN = "1127154035337"
PATH = f"/api/companies/{INN}/contacts"
DIRECTORY = f"https://gororg.ru/company/{INN}/"
ALTERNATIVE = f"https://companium.ru/id/{OGRN}"
HOME = "https://company.example/"
HEADER = f"<title>Компания (ИНН {INN}, ОГРН {OGRN})</title>"
WEBSITE = '<div class="info-row"><span class="info-label">Сайт</span><span class="contact-line"><a href="https://company.example">company.example</a></span></div>'
EMAIL = '<div class="info-row"><span class="info-label">E-mail</span><span class="contact-line"><a href="mailto:ADMIN@company.example">Адрес</a></span></div>'


@pytest.fixture
def pages(monkeypatch):
    documents = {}
    def read(url, *, timeout, check_redirect=None):
        assert 0 < timeout <= 4
        response = documents[url]
        if isinstance(response, Exception):
            raise response
        return url, response

    monkeypatch.setattr(lookup, "fetch_robots", lambda url, timeout: "")
    monkeypatch.setattr(lookup, "fetch_page", read)
    monkeypatch.setattr(mvp, "get_company_by_inn", lambda inn: Company(
        name="Тест", inn=inn, ogrn=OGRN, as_of="2026-11-10") if inn == INN else None)
    return documents


def test_api_search_follows_same_site_and_prioritizes_company_mail(pages):
    pages[DIRECTORY] = HEADER + WEBSITE + EMAIL + '<footer><a href="https://vk.com/directory">О нас</a></footer>'
    pages[HOME] = """
        <a href="/contacts/">Связаться</a><a href="/rekvizity/">Реквизиты</a>
        <a href="https://other.example/contacts">Филиал</a>
        <a href="mailto:branch@company.example">Филиал</a>
        <article><a href="https://vk.com/irrelevant">Новости</a></article>
        <div class="promo"><a href="https://t.me/notours">Партнёры</a></div>
        <a href="https://vk.com/company?from=site">VK</a>
        <a href="//max.ru/u/xY_2GHde">MAX</a>
    """
    pages[HOME + "contacts/"] = """
        <a href="https://t.me/company_news?utm_source=site">Telegram</a>
        <a href="mailto:info@company.example?subject=Hello">Написать</a>
        INFO@company.example
    """
    pages[HOME + "rekvizity/"] = f'<p>ИНН / КПП: <b>{INN}</b> / 123456789</p>'
    response = TestClient(app).get(PATH)
    assert response.status_code == 200
    result = CompanyContacts.model_validate(response.json())
    assert result.inn == INN and result.status == "ok" and result.checked_at.tzinfo
    assert [(c.channel, c.value, str(c.source_url)) for c in result.contacts] == [
        ("telegram", "https://t.me/company_news", HOME + "contacts/"),
        ("max", "https://max.ru/u/xY_2GHde", HOME),
        ("vk", "https://vk.com/company", HOME),
        ("email", "info@company.example", HOME + "contacts/"),
    ]


def test_directory_only_uses_contact_section_for_matching_inn(pages):
    pages[DIRECTORY] = HEADER + '<a href="mailto:admin@directory.example">Поддержка</a>'
    pages[ALTERNATIVE] = HEADER + """
        <section><h2 id="contacts">Контакты</h2><div>
        <strong>Электронная почта</strong><a href="mailto:office@company.example">Почта</a>
        <strong>Веб-сайт</strong>—</div>
        <a href="https://other.example/edit">Редактировать</a></section>
    """
    result = lookup.collect_contacts(INN, ogrn=OGRN)
    assert result.status == "ok"
    assert [c.value for c in result.contacts] == ["office@company.example"]
    pages[ALTERNATIVE] = pages[ALTERNATIVE].replace(INN, "5260200603")
    with pytest.raises(OSError):
        lookup.collect_contacts(INN, ogrn=OGRN)


@pytest.mark.parametrize("content", [
    f"<article>Победитель, ИНН {INN}</article>",
    f'<div hidden>ИНН {INN}</div>', f'<div class="news-item">ИНН {INN}</div>',
    f"ИНН {INN}0", "ИНН 5260200603", f"ИНН 5260200603, ИНН {INN}", INN, "",
])
def test_site_without_unambiguous_identity_cannot_supply_contacts(pages, content):
    pages[HOME] = content + '<a href="https://t.me/outsider">Редакция</a>'
    response = TestClient(app).get(PATH, params={"website": "company.example"})
    assert response.status_code == 200
    assert response.json()["status"] == "unconfirmed" and not response.json()["contacts"]


def test_empty_partial_error_and_recovery(pages):
    pages[HOME] = f"ИНН {INN}"
    assert lookup.collect_contacts(INN, website=HOME).status == "empty"
    pages[DIRECTORY] = HEADER + EMAIL + WEBSITE
    pages[HOME] = OSError("private diagnostics")
    partial = lookup.collect_contacts(INN)
    assert partial.status == "partial" and [c.value for c in partial.contacts] == ["admin@company.example"]
    response = TestClient(app).get(PATH, params={"website": HOME})
    assert response.status_code == 503 and "private diagnostics" not in response.text
    pages[HOME] = f"ИНН {INN} <span>office@company.example</span>"
    assert lookup.collect_contacts(INN, website=HOME).contacts[0].value == "office@company.example"


def test_robots_block_and_untrusted_input_never_reach_pages(pages, monkeypatch):
    client = TestClient(app)
    assert client.get("/api/companies/123/contacts").status_code == 422
    assert client.get("/api/companies/5260200603/contacts").status_code == 404
    for address in ("localhost", "http://company.example", "https://company.example/?inn=" + INN):
        assert client.get(PATH, params={"website": address}).status_code == 422
    monkeypatch.setattr(lookup, "fetch_robots", Mock(return_value="User-agent: *\nDisallow: /"))
    assert client.get(PATH, params={"website": HOME}).status_code == 503


@pytest.mark.parametrize("link", [
    "https://vk.com/share.php?url=x", "https://t.me/share/url?url=x", "https://t.me/company/456",
    "https://max.ru.evil.example/name", "https://vk.com@evil.example/company", "https://vk.com/wall-1_1",
    "javascript:alert(1)", "https://vk.com/away.php?to=https://evil.example",
])
def test_only_direct_links(link):
    assert not social_link(link)
    with pytest.raises(ValueError):
        CompanyContact(channel="vk", value=link, source_url=HOME)
