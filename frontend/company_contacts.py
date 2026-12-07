"""Поиск публичных контактов из раскрытой карточки компании."""
from dataclasses import dataclass
from html import escape
import os
from urllib.parse import quote
from zoneinfo import ZoneInfo

import streamlit as st

from frontend.data_provider import DataUnavailable, load_company_contacts
from shared.company_contacts import CompanyContacts

CHANNELS = {"telegram": "Telegram", "max": "MAX", "vk": "VK", "email": "Электронная почта"}
MOSCOW = ZoneInfo("Europe/Moscow")


@dataclass
class _Search:
    automatic: CompanyContacts | None = None
    site: CompanyContacts | None = None
    error: str | None = None
    used_site: bool = False

    def run(self, inn, website, *, token=None):
        try:
            result = load_company_contacts(inn, website or None, token=token) if token else load_company_contacts(inn, website or None)
        except DataUnavailable as exc:
            self.error = str(exc)
            return
        self.error = None
        self.used_site = bool(website)
        if website:
            self.site = result
        else:
            self.automatic = result


def _show_result(search: _Search):
    latest = search.site if search.used_site else search.automatic
    if search.error:
        st.warning(search.error)
        if any(result and result.contacts for result in (search.site, search.automatic)):
            st.caption("Показаны контакты из предыдущего поиска.")
    elif latest is None:
        return
    elif latest.status == "unconfirmed":
        st.info("Не удалось связать сайт с ИНН этой компании. Укажите другой сайт.")
    elif latest.status == "empty":
        st.info("На указанном сайте контакты не найдены. Проверьте адрес или укажите другой сайт."
                if search.used_site else "Контакты не найдены по ИНН. Укажите сайт компании или повторите поиск позже.")
    elif latest.status == "partial":
        st.warning("Часть источников не удалось проверить. Повторите поиск позже.")

    # Prefer the supplied site's source when directories point to the same account.
    seen = set()
    for result in (search.site, search.automatic):
        if not result:
            continue
        unique = []
        for contact in result.contacts:
            key = (contact.channel, contact.value)
            if key not in seen:
                seen.add(key)
                unique.append(contact)
        if unique or (not search.error and result is latest and not result.contacts):
            checked = result.checked_at.astimezone(MOSCOW)
            label = "Сайт с ИНН" if result is search.site and unique else "Поиск по ИНН"
            st.caption(f"{label} {result.inn} · {checked:%d.%m.%Y в %H:%M} МСК")
            _contact_links(unique)


def _contact_links(contacts):
    by_source = {}
    for contact in contacts:
        href = "mailto:" + quote(contact.value, safe="@.+-_") if contact.channel == "email" else contact.value
        address = contact.value.removeprefix("https://")
        by_source.setdefault(str(contact.source_url), []).append(
            f'<div><dt>{CHANNELS[contact.channel]}</dt><dd><a href="{escape(href)}" '
            f'target="_blank" rel="noopener noreferrer">{escape(address)}</a></dd></div>'
        )
    for source, links in by_source.items():
        st.html(f'<dl class="company-contacts">{"".join(links)}</dl>'
                f'<div class="company-contact-source">Источник · <a href="{escape(source)}" '
                f'target="_blank" rel="noopener noreferrer">{escape(source.removeprefix("https://"))}</a></div>')


@st.fragment
def company_contacts(inn: str, key: str):
    token = st.session_state.get("rec_token") or st.session_state.get("admin_token")
    if os.getenv("FACTSCOPE_MODE") == "production" and not token:
        st.caption("Поиск контактов доступен после входа менеджера.")
        st.session_state.pop("company_contact_searches", None)
        return
    # A company can appear in several open cards. Share results, but keep each form independent.
    searches = st.session_state.setdefault("company_contact_searches", {})
    prefix = f"contacts_{key}_{inn}"
    first = inn not in searches
    if first:
        start = st.empty()
        if not start.button("Найти контакты", key=f"{prefix}_find", icon=":material/contact_mail:",
                            help="Поиск Telegram, MAX, VK и электронной почты по ИНН"):
            return
        start.empty()

    output = st.container()
    with st.form(f"{prefix}_form", border=False, width=620):
        with st.container(horizontal=True, vertical_alignment="bottom"):
            website = st.text_input("Сайт компании (необязательно)", placeholder="https://example.ru",
                                    width=390, max_chars=2048, key=f"{prefix}_website",
                                    help="Укажите сайт, на котором есть ИНН компании. Оставьте поле пустым для поиска по справочникам.")
            retry = st.form_submit_button("Повторить поиск", key=f"{prefix}_retry")

    search = searches.setdefault(inn, _Search())
    with output:
        st.markdown("**Контакты компании**")
        if first or retry:
            with st.spinner("Проверяем сайт компании…" if website.strip() else "Ищем контакты по ИНН…"):
                search.run(inn, website.strip(), token=token)
        _show_result(search)
