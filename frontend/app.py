import os
import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from frontend.data_provider import DataUnavailable, load_company, load_events
from frontend.filters import select_clients
from frontend.config import INDUSTRIES

EVENT_LABELS = {"construction_tender_won": "Победа в строительном тендере"}


def reset_filters():
    for key in ("search", "event_type", "selection", "selection_error", "company_details"):
        st.session_state.pop(key, None)


def company_card(company, demo):
    details = st.session_state.setdefault("company_details", {})
    inn = company["inn"]
    registry = details.get(inn) or {}
    with st.container(border=True):
        st.subheader(company["name"])
        st.caption(f'ИНН {inn} · Регион: {registry.get("region") or company.get("region") or "не указан"}')
        events = company["events"]
        st.write(events[0]["description"])
        st.caption(f'Дата события: {events[0].get("event_date") or "не предоставлена"}')
        if len(events) > 1:
            st.caption(f"Событий в выборке: {len(events)}")
        products = dict.fromkeys(t["product"] for event in events for t in event["triggers"])
        st.write("**Потенциально подходящие продукты:** " + "; ".join(products))
        with st.expander("Подробнее о компании и событиях"):
            if not demo and inn not in details:
                if st.button("Загрузить сведения из реестра", key=f"registry-{inn}"):
                    with st.spinner("Загружаем сведения…"):
                        try:
                            details[inn] = load_company(inn)
                            st.rerun()
                        except DataUnavailable as exc:
                            st.error(str(exc))
            if not demo and inn in details and details[inn] is None:
                st.caption("Компания не найдена в реестре.")
            if registry.get("ogrn") or registry.get("ogrnip"):
                st.write("ОГРН / ОГРНИП: " + (registry.get("ogrn") or registry["ogrnip"]))
            code = registry.get("main_okved") or company.get("okved")
            st.write("Отрасль: " + (INDUSTRIES.get(code, code) if code else "не указана"))
            st.write("Категория МСП: " + (registry.get("category") or company.get("category") or "не указана"))
            for event in events:
                st.markdown("---")
                st.write(EVENT_LABELS.get(event["event_type"], event["event_type"]))
                st.caption(f'Дата события: {event.get("event_date") or "не предоставлена"}')
                st.write(event["description"])
                for trigger in event["triggers"]:
                    st.write("**Причина попадания в выборку:** " + trigger["reason"])
                    st.write("**Возможная потребность / продукт:** " + trigger["product"])
                st.caption("Рекомендация — повод для проверки потребности, а не подтверждённое намерение клиента.")
                if demo:
                    st.caption("Учебное событие: реального первоисточника нет.")
                else:
                    for source in event["sources"]:
                        st.link_button(source["name"], source["url"])


def constructor(mode):
    demo = mode == "demo"
    st.markdown('<p style="font-size:1.05rem;letter-spacing:.02em;color:#d4a6ba;font-weight:700;margin:0">FactScope</p>', unsafe_allow_html=True)
    st.title("Конструктор целевой выборки")
    st.caption("Поиск потенциальных клиентов МСП по значимым бизнес-событиям · ПСБ")
    if demo:
        st.warning("Демонстрационный режим: компании и события вымышлены.")
    else:
        st.caption("Режим API · опубликованные подтверждённые события")
    with st.container(border=True, key="company_panel"):
        st.subheader("Параметры выборки")
        left, right = st.columns(2)
        with left:
            search = st.text_input("Название или ИНН", key="search", placeholder="Все компании")
        with right:
            category = st.selectbox("Бизнес-событие", [None, *EVENT_LABELS], key="event_type",
                                    format_func=lambda value: EVENT_LABELS.get(value, "Все события"))
        left, right = st.columns(2)
        with left:
            submit = st.button("Сформировать выборку", type="primary", use_container_width=True)
        with right:
            st.button("Сбросить фильтры", on_click=reset_filters, use_container_width=True)
    if submit:
        st.session_state.pop("selection", None)
        st.session_state.pop("selection_error", None)
        st.session_state.pop("company_details", None)
        with st.spinner("Получаем события и формируем выборку…"):
            try:
                st.session_state["selection"] = select_clients(load_events(mode), search, category)
            except DataUnavailable as exc:
                st.session_state["selection_error"] = str(exc)
    if st.session_state.get("selection_error"):
        st.error(st.session_state["selection_error"])
        return
    result = st.session_state.get("selection")
    if result is None:
        st.info("Нажмите «Сформировать выборку». Фильтры можно оставить пустыми.")
        return
    st.subheader(f"Потенциальные клиенты · {len(result)}")
    st.caption("Результаты последней сформированной выборки.")
    if not result:
        st.info("Подходящих компаний пока нет. Измените параметры или повторите поиск позже.")
    for company in result:
        company_card(company, demo)


st.set_page_config(page_title="FactScope · События МСП", layout="wide")
st.markdown(f"<style>{Path(__file__).with_name('style.css').read_text(encoding='utf-8')}</style>", unsafe_allow_html=True)
mode = os.getenv("FACTSCOPE_FRONTEND_MODE", os.getenv("OBSIDIAN_FRONTEND_MODE", "api"))
constructor(mode)
