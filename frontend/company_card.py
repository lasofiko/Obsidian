"""Shared expandable card, registry details and attributed evidence."""
from datetime import date
from html import escape
from urllib.parse import urlsplit

import streamlit as st

from frontend.config import EVIDENCE_LABELS, INDUSTRIES

STRUCTURED = {"purchase_number": "Номер закупки", "lot": "Лот", "winner_inn": "ИНН победителя",
              "supplier_status": "Статус поставщика"}
METRICS = {"revenue": "Выручка", "profit": "Прибыль", "receivables": "Дебиторская задолженность",
           "inventory": "Запасы", "raw_material_cost": "Затраты на сырьё"}


def expandable_card(title, key, *, expanded=False):
    punctuation = "\\*_[]<>" + chr(96)
    label = "".join("\\" + char if char in punctuation else char for char in " ".join(str(title).split()))
    return st.expander(label, key=key, expanded=expanded, on_change="rerun")


def safe_source(url):
    try:
        value = urlsplit(str(url))
        if value.scheme in ("https", "http") and value.hostname and not value.username and not value.password:
            return value.geturl()
    except ValueError:
        pass
    return None


def source_link(label, url, key=None):
    if safe := safe_source(url):
        st.link_button(label or "Первоисточник", safe, key=key)
    else:
        st.caption("Прямая ссылка отсутствует.")


def format_date(value):
    if not value:
        return "Нет данных"
    try:
        return date.fromisoformat(str(value)[:10]).strftime("%d.%m.%Y")
    except ValueError:
        return str(value)


def industry_label(code):
    if not code:
        return None
    return INDUSTRIES.get(code) or next((label for item, label in INDUSTRIES.items() if item.startswith(code + ".")),
                                        f"ОКВЭД {code}")


def company_facts(company, inn=None):
    if name := company.get("full_name") or company.get("name"):
        st.text(name)
    if inn or company.get("inn"):
        st.caption("ИНН")
        st.code(inn or company["inn"], language=None)
    else:
        st.caption("ИНН не установлен.")
    facts = [
        ("Сокращённое наименование", company.get("short_name")),
        ("ОГРН" if company.get("ogrn") else "ОГРНИП", company.get("ogrn") or company.get("ogrnip")),
        ("Правовая форма", company.get("legal_form")), ("Регион", company.get("region")),
        ("Юридический адрес", company.get("legal_address")), ("Основной ОКВЭД", company.get("main_okved")),
        ("Отрасль", industry_label(company.get("main_okved"))), ("Категория МСП", company.get("category")),
        ("Дата регистрации", company.get("registered_on")), ("Статус", company.get("legal_status")),
        ("Численность", company.get("employees")), ("Снимок реестра", company.get("as_of")),
    ]
    for label, value in facts:
        if value is not None and value != "":
            st.text(f"{label} · {value}")
    if company.get("website"):
        source_link("Сайт компании", company["website"])


def show_evidence(documents, key, *, link_clicked=None):
    if not documents:
        st.warning("Подтверждающий фрагмент отсутствует.")
        return
    for number, doc in enumerate(documents):
        label = "Основной источник" if number == 0 else "Дополнительное подтверждение"
        st.caption(f"{label} · {doc.get('source_name') or 'Название не указано'}")
        if doc.get("title"):
            st.text(doc["title"])
        dates = [f"{name} {format_date(doc[field])}" for name, field in (
            ("Публикация", "published_at"), ("Получено", "collected_at"), ("Обработано", "processed_at")) if doc.get(field)]
        if dates:
            st.caption(" · ".join(dates))
        if doc.get("source_type"):
            types = {"tender_protocol": "итоговый протокол", "structured_signal": "официальная запись",
                     "news_event": "публикация"}
            st.caption(f"Тип источника · {types.get(doc['source_type'], doc['source_type'])}")
        for fragment in doc.get("fragments", []):
            st.caption(EVIDENCE_LABELS.get(fragment.get("kind"), "Дословная цитата"))
            st.html(f'<blockquote class="studio-quote">{escape(fragment["quote"])}</blockquote>')
        if fields := doc.get("structured"):
            st.caption("Структурированное доказательство")
            for name, value in fields.items():
                if name == "financial_periods":
                    for period in value:
                        measures = ", ".join(f"{METRICS.get(k, k)} {v}" for k, v in period["values"].items())
                        st.text(f"{period['year']} · {period['unit']} · {measures}")
                else:
                    st.text(f"{STRUCTURED.get(name, name)} · {value}")
        url = safe_source(doc.get("url"))
        if url and link_clicked:
            link_clicked(doc, f"{key}_{number}")
        else:
            source_link("Открыть первоисточник", url, key=f"{key}_{number}_link")
