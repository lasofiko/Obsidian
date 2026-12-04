import os
import sys
from pathlib import Path

import pandas as pd
import requests
import streamlit as st

# CLI Streamlit добавляет каталог скрипта; модули frontend находятся в корне проекта.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from frontend.config import COMPANY_COLUMNS, INDUSTRIES, OPTIONS, SIGNAL_COLUMNS
from frontend.data_provider import load_data
from frontend.filters import display_rows, select_data


def api_feed():
    """Существующая лента для проверки интеграции с backend."""
    st.title("FactScope · События компаний МСП")
    st.button("Обновить ленту")
    try:
        response = requests.get(os.getenv("API_URL", "http://localhost:8000") + "/events", timeout=8)
        response.raise_for_status()
    except requests.RequestException:
        st.error("Не удалось загрузить ленту. Проверьте доступность API.")
        return
    events = response.json()
    if not events:
        st.info("Подтверждённых событий пока нет.")
    for event in events:
        with st.container(border=True):
            st.subheader(event["company_name"])
            st.caption(f'ИНН {event["inn"]}')
            st.text(event["description"])
            for trigger in event["triggers"]:
                st.write(trigger["reason"])
            for source in event["sources"]:
                st.link_button(source["name"], source["url"])


def reset_filters():
    for key in (*OPTIONS, "search", "start", "end", "min_sources"):
        st.session_state.pop(key, None)


def table(rows, columns):
    return pd.DataFrame(display_rows(rows, columns), columns=list(columns.values()))


def download(label, rows, columns, filename):
    csv = table(rows, columns).to_csv(index=False).encode("utf-8-sig")
    st.download_button(label, csv, file_name=filename, mime="text/csv", key=filename)


def constructor():
    st.markdown(
        '<p style="font-size:1.05rem;letter-spacing:.02em;color:#d4a6ba;font-weight:700;margin:0">FactScope</p>',
        unsafe_allow_html=True,
    )
    st.title("Конструктор целевой выборки")
    st.caption("Интеллектуальный движок событий МСП · ПСБ")
    st.warning("Демонстрационный режим: компании, события и рекомендации вымышлены.")
    company_side, event_side = st.columns([1, 1.15], gap="medium")
    company_panel = company_side.container(border=True, key="company_panel")
    company_panel.subheader("Характеристики компаний")
    left, right = company_panel.columns(2)
    with left:
        st.multiselect("Отрасль / ОКВЭД", OPTIONS["okved"], key="okved", placeholder="Все отрасли",
                       format_func=lambda code: f"{code} — {INDUSTRIES[code]}")
        st.multiselect("Категория МСП", OPTIONS["category"], key="category", placeholder="Все категории")
    with right:
        st.multiselect("Регион", OPTIONS["region"], key="region", placeholder="Все регионы")
        st.text_input("Название или ИНН", key="search", placeholder="Поиск")

    event_panel = event_side.container(border=True, key="event_panel")
    event_panel.subheader("Характеристики событий и рекомендаций")
    left, right = event_panel.columns(2)
    with left:
        st.multiselect("Тип события", OPTIONS["event_type"], key="event_type", placeholder="Все события")
        st.multiselect("Продукт или риск", OPTIONS["recommendation"], key="recommendation", placeholder="Все продукты")
        st.multiselect("Тип сигнала", OPTIONS["signal_type"], key="signal_type", placeholder="Все сигналы")
    with right:
        st.date_input("Дата события с", value=None, key="start")
        st.date_input("Дата события по", value=None, key="end")
        st.selectbox("Минимум независимых источников", [None, 1, 2, 3],
                     format_func=lambda n: "Любое количество" if n is None else str(n),
                     key="min_sources")

    left, right = st.columns(2)
    with left:
        submit = st.button("Сформировать выборку", type="primary", use_container_width=True)
    with right:
        st.button("Сбросить фильтры", on_click=reset_filters, use_container_width=True)
    if submit:
        filters = {key: st.session_state[key]
                   for key in (*OPTIONS, "search", "start", "end", "min_sources")}
        if filters["start"] and filters["end"] and filters["start"] > filters["end"]:
            st.error("Дата начала периода должна быть раньше даты окончания или равна ей.")
        else:
            st.session_state["selection"] = select_data(*load_data(), filters)

    result = st.session_state.get("selection")
    if result is None:
        st.info("Нажмите «Сформировать выборку». Можно оставить все фильтры пустыми.")
        return
    st.subheader("Результаты последней выборки")
    st.caption("Изменения фильтров применяются при следующем формировании выборки.")
    metrics = st.columns(4)
    for column, (label, key) in zip(metrics, [
        ("Компаний в сегменте", "segment"), ("Компаний с сигналами", "companies"),
        ("Продуктовых рекомендаций", "sales"), ("Риск-сигналов", "risks"),
    ]):
        column.metric(label, len(result[key]))
    if not result["signals"]:
        st.info("По выбранным условиям подходящих сигналов нет.")
    tabs = st.tabs(["Все сигналы", "Продуктовые рекомендации", "Риск-сигналы"])
    for tab, key in zip(tabs, ("signals", "sales", "risks")):
        with tab:
            st.dataframe(table(result[key], SIGNAL_COLUMNS), hide_index=True)

    with st.container(border=True, key="export_panel"):
        st.subheader("Скачать CSV")
        left, right = st.columns(2)
        with left:
            download("Все компании выбранного сегмента", result["segment"], COMPANY_COLUMNS, "segment.csv")
            download("Компании с подходящими сигналами", result["companies"], COMPANY_COLUMNS, "companies_with_signals.csv")
        with right:
            download("Продуктовые рекомендации", result["sales"], SIGNAL_COLUMNS, "sales.csv")
            download("Риск-сигналы", result["risks"], SIGNAL_COLUMNS, "risks.csv")


st.set_page_config(page_title="FactScope · События МСП", layout="wide")
st.markdown(f"<style>{Path(__file__).with_name('style.css').read_text(encoding='utf-8')}</style>",
            unsafe_allow_html=True)
if os.getenv("FACTSCOPE_FRONTEND_MODE", os.getenv("OBSIDIAN_FRONTEND_MODE", "demo")) == "api":
    api_feed()
else:
    constructor()
