import os
import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from frontend.data_provider import DataUnavailable, load_company, load_companies, load_events, load_filter_options, load_demo_observations
from frontend.filters import select_clients
from frontend.company_card import company_facts, expandable_card
from frontend.company_contacts import company_contacts
from frontend.config import EVIDENCE_LABELS, INDUSTRIES, PAYMENT_EVENT_LABELS

EVENT_LABELS = {"construction_tender_won": "Победа в строительном тендере",
                "court_enforcement": "Судебное взыскание",
                "funding_received": "Получение финансирования",
                "production_launch": "Запуск производства",
                "vacancy_published": "Публикация вакансии", **PAYMENT_EVENT_LABELS}
STAGE_LABELS = {"planned": "Запланировано", "announced": "Объявлено", "in_progress": "В процессе",
                "completed": "Состоялось", "cancelled": "Отменено", "published": "Опубликовано"}


def reset_filters():
    for key in ("search", "event_type", "region", "category", "okved", "rule_id", "product", "date_from", "date_to", "selection", "selection_observations", "selection_error", "company_details"):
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
        products = dict.fromkeys(t["product"] for event in events for t in event["triggers"] if t.get("product") and t["type"] == "product")
        if products:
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
                    if trigger.get("product") and trigger["type"] == "product":
                        st.write("**Возможная потребность / продукт:** " + trigger["product"])
                    elif trigger["type"] == "risk":
                        st.caption("Риск-сигнал")
                st.caption("Рекомендация — повод для проверки потребности, а не подтверждённое намерение клиента.")
                if demo:
                    st.caption("Учебное событие: реального первоисточника нет.")
                else:
                    for source in event["sources"]:
                        st.link_button(source["name"], source["url"])
                    for evidence in event.get("evidence", []):
                        st.markdown("**" + EVIDENCE_LABELS.get(evidence.get("kind"), "Подтверждающая цитата") + "**")
                        st.text(evidence["quote"])


def registry_search():
    st.caption("Поиск по реестру МСП. Наличие компании в реестре не означает наличие банковской рекомендации.")
    with st.form("registry_lookup", border=False):
        query = st.text_input("Название компании или ИНН", key="registry_search", max_chars=200).strip()
        submitted = st.form_submit_button("Найти в реестре")
    if submitted:
        st.session_state.pop("registry_results", None)
        st.session_state.pop("registry_submitted_query", None)
        st.session_state.pop("registry_error", None)
        if not query:
            st.session_state["registry_error"] = "Введите название или ИНН."
        else:
            with st.spinner("Ищем компании в реестре МСП…"):
                try:
                    st.session_state["registry_results"] = load_companies(query)
                    st.session_state["registry_submitted_query"] = query
                except DataUnavailable as exc:
                    st.session_state["registry_error"] = str(exc)
    if error := st.session_state.get("registry_error"):
        st.error(error)
    if (results := st.session_state.get("registry_results")) is not None:
        summary = f"Найдено {len(results)} (до 50 записей)"
        if submitted_query := st.session_state.get("registry_submitted_query"):
            summary = f"Запрос «{submitted_query}» · {summary.lower()}"
        st.text(summary)
        if not results:
            st.info("В реестре нет компаний по этому запросу. Проверьте ИНН или измените название.")
        for company in results:
            with st.container(border=True):
                panel = expandable_card(company["name"], "registry_" + company["inn"])
                if panel.open:
                    with panel:
                        company_facts(company)
                        company_contacts(company["inn"], "registry")
                else:
                    st.caption(f'ИНН {company["inn"]} · Регион: {company.get("region") or "не указан"}')


def observation_cards(rows):
    grouped = {}
    for row in rows:
        name = row.get('company_name') or row.get('industry') or 'Компания не определена'
        key = row.get('inn') or name
        grouped.setdefault(key, (name, []))[1].append(row)
    for name, events in grouped.values():
        with st.container(border=True):
            st.subheader(name)
            st.caption(f"ИНН: {events[0].get('inn') or 'не подтверждён'} · Рекомендации не сформированы")
            st.write(f"Сведений из источников: {len(events)}")
            for row in events:
                st.markdown('---')
                st.write(f"**{EVENT_LABELS.get(row['event_type'], row['event_type'])}** · {STAGE_LABELS.get(row['stage'], row['stage'])}")
                st.caption(('Дата публикации: ' if row['date_kind'] == 'publication' else 'Дата события: ') + (row.get('event_date') or 'не указана'))
                if row.get('region'):
                    st.caption('Регион: ' + row['region'])
                st.write(row['description'])
                st.caption('Контрольная новостная разметка' if row['kind'] == 'news' else 'Объявление о вакансии; рост найма не подтверждён')
                with st.expander('Подтверждающий фрагмент'):
                    st.write(row['evidence'])
                    st.link_button(row['source']['name'], row['source']['url'], key=f"observation-{row['id']}")


def constructor(mode):
    demo = mode == "demo"
    archive_demo = not demo and os.getenv("FACTSCOPE_DEMO_DATA") == "1"
    st.html('<p class="demo-brand">FactScope</p>')
    st.title("Конструктор целевой выборки")
    st.caption("Поиск потенциальных клиентов МСП по значимым бизнес-событиям · ПСБ")
    if demo:
        st.warning("Демонстрационный режим: компании и события вымышлены.")
    else:
        st.caption("Режим API · сведения из открытых источников и банковские рекомендации" if archive_demo else "Режим API · опубликованные подтверждённые события")
        modes = ["Общая выборка" if archive_demo else "Бизнес-события", "Реестр МСП"]
        if archive_demo:
            st.warning("Демонстрационный стенд: контрольная запись МСП и материалы из архива.")
        selected_mode = st.radio("Режим поиска", modes, horizontal=True)
        if selected_mode == "Реестр МСП":
            registry_search()
            return
    options = {}
    if not demo:
        try:
            options = load_filter_options()
            if archive_demo:
                for key, values in load_demo_observations(options=True).items():
                    options[key] = sorted(set(options.get(key, [])) | set(values))
        except DataUnavailable as exc:
            st.warning(str(exc))
    with st.container(border=True, key="company_panel"):
        st.subheader("Параметры выборки")
        left, right = st.columns(2)
        with left:
            search = st.text_input("Название или ИНН", key="search", placeholder="Все компании")
        with right:
            category = st.selectbox("Тип события" if archive_demo else "Бизнес-событие", [None, *(["construction_tender_won"] if demo else options.get("event_types", []))], key="event_type",
                                    format_func=lambda value: EVENT_LABELS.get(value, value or "Все события"))
        filters = {"search": search, "event_type": category}
        if not demo:
            for label, key, values in (("Регион", "region", "regions"), ("Категория МСП", "category", "categories"),
                                       ("ОКВЭД", "okved", "okveds"), ("Правило", "rule_id", "rule_ids"),
                                       ("Банковский продукт", "product", "products")):
                if options.get(values):
                    filters[key] = st.selectbox(label, [None, *options[values]], key=key,
                                                format_func=lambda value: value or "Все")
            if options.get("event_dates"):
                start, end = st.columns(2)
                with start:
                    filters["date_from"] = st.date_input("С даты события / публикации" if archive_demo else "С даты события", value=None, key="date_from")
                with end:
                    filters["date_to"] = st.date_input("По дату события / публикации" if archive_demo else "По дату события", value=None, key="date_to")
        left, right = st.columns(2)
        with left:
            submit = st.button("Сформировать выборку", type="primary", width="stretch")
        with right:
            st.button("Сбросить фильтры", on_click=reset_filters, width="stretch")
    if submit:
        st.session_state.pop("selection", None)
        st.session_state.pop("selection_observations", None)
        st.session_state.pop("selection_error", None)
        st.session_state.pop("company_details", None)
        with st.spinner("Получаем события и формируем выборку…"):
            try:
                if demo:
                    st.session_state["selection"] = select_clients(load_events(mode), search, category)
                else:
                    st.session_state["selection"] = select_clients(load_events(mode, filters), include_risks=True)
                    if archive_demo:
                        st.session_state["selection_observations"] = load_demo_observations(filters)
            except DataUnavailable as exc:
                st.session_state["selection_error"] = str(exc)
    if st.session_state.get("selection_error"):
        st.error(st.session_state["selection_error"])
        return
    result = st.session_state.get("selection")
    if result is None:
        st.info("Нажмите «Сформировать выборку». Фильтры можно оставить пустыми.")
        return
    observations = st.session_state.get("selection_observations", []) if archive_demo else []
    st.subheader(f"Подтверждённые рекомендации · {len(result)}" if archive_demo else f"Потенциальные клиенты · {len(result)}")
    st.caption("Результаты последней сформированной выборки.")
    if not result and not observations:
        st.info("Подходящих компаний пока нет. Измените параметры или повторите поиск позже.")
    for company in result:
        company_card(company, demo)
    if archive_demo and observations:
        st.subheader(f"Сведения из источников · {len(observations)}")
        observation_cards(observations)


st.set_page_config(page_title="FactScope · События МСП", layout="wide")
mode = os.getenv("FACTSCOPE_FRONTEND_MODE", os.getenv("OBSIDIAN_FRONTEND_MODE", "api"))
if mode == "demo":
    css = "\n".join(Path(__file__).with_name(name).read_text(encoding="utf-8")
                    for name in ("style.css", "selectors.css"))
    st.markdown(f"<style>{css}</style>", unsafe_allow_html=True)
    constructor(mode)
else:
    from frontend.studio import studio
    studio(os.getenv("FACTSCOPE_DEMO_DATA") == "1", registry_search)
