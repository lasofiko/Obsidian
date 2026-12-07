"""Published support programs and their preliminary company selections."""

from math import ceil
import re
from zoneinfo import ZoneInfo

import streamlit as st

from frontend.company_card import expandable_card
from frontend.company_contacts import company_contacts
from frontend.data_provider import DataUnavailable, load_sector_companies, load_sector_programs

MOSCOW = ZoneInfo("Europe/Moscow")
COMPANY_PAGE_SIZE = 8
INN_QUERY = re.compile(r"(?:[0-9]{10}|[0-9]{12})")
STAGES = {
    "open": ("Приём открыт", "ok"),
    "scheduled": ("Приём ещё не открыт", "review"),
    "closed": ("Подборка снята", "archive"),
}
EVIDENCE_TITLES = {"decision": "Решение о проведении отбора", "date": "Официальное окно приёма",
                   "scope": "Условие из документа", "cancellation": "Документ об отзыве"}
AMENDMENT_LABELS = {"no_change": "Проверенные условия отбора сохранены",
                    "requires_review": "Требуется проверка условий отбора"}


def _show_conditions(program):
    with st.container(border=True, key="sector_conditions"):
        st.subheader("Условия и доказательства")
        for evidence in program.evidence:
            st.caption(EVIDENCE_TITLES.get(evidence.kind, "Цитата из источника"))
            st.text(evidence.quote)
            if evidence.source_url != program.source_url:
                st.link_button("Открыть источник цитаты", str(evidence.source_url))
        if not program.evidence:
            st.info("Цитаты к условиям отсутствуют в ответе API. Проверьте первоисточник.")
        if program.amendments:
            st.subheader("Поправки к программе")
            for amendment in program.amendments:
                st.link_button(amendment.title, str(amendment.source_url))
                st.caption(AMENDMENT_LABELS[amendment.status])
                st.text(amendment.reason)


def _show_companies(program):
    st.subheader("Предварительная выборка")
    if program.stage == "scheduled":
        st.info("Компании появятся после открытия приёма заявок.")
        return
    if program.stage == "closed":
        st.info("Подборка недоступна после завершения или отзыва программы.")
        return
    if not program.matched_count:
        st.info("В этой подборке пока нет опубликованных компаний.")
        return

    st.caption(f"Найдено компаний: {program.matched_count}. Условия участия нужно подтвердить отдельно.")
    inn = st.text_input("Найти компанию по ИНН", placeholder="10 или 12 цифр", max_chars=12,
                        key=f"sector_companies_inn_{program.program_id}").strip()
    if inn and not INN_QUERY.fullmatch(inn):
        st.info("Введите ИНН из 10 или 12 цифр.")
        return
    page_count = ceil(program.matched_count / COMPANY_PAGE_SIZE)
    page = 1
    if not inn and page_count > 1:
        page_key = f"sector_companies_page_{program.program_id}"
        if st.session_state.get(page_key, 1) > page_count:
            st.session_state[page_key] = page_count
        page = st.number_input("Страница компаний", min_value=1, max_value=page_count, step=1,
                               key=page_key, width=180)
    with st.spinner("Загружаем компании из подборки…"):
        try:
            companies = load_sector_companies(program.program_id, limit=COMPANY_PAGE_SIZE,
                                              offset=(page - 1) * COMPANY_PAGE_SIZE, inn=inn)
        except DataUnavailable as exc:
            st.error(str(exc))
            return
    if not companies:
        st.info("Компания с этим ИНН отсутствует в текущей подборке." if inn
                else "На этой странице компаний пока нет. Обновите программу.")
        return
    for index, company in enumerate(companies):
        with st.container(border=True):
            card = expandable_card(company.company_name, f"sector_{program.program_id}_{page}_{index}_{company.inn}",
                                   expanded=True)
            st.caption(f"ИНН {company.inn} · {company.region} · Основной ОКВЭД {company.main_okved}")
            if card.open:
                with card:
                    st.caption(f"Снимок реестра от {company.registry_as_of:%d.%m.%Y}")
                    st.text(company.reason)
                    if company.risk_review:
                        st.warning("Риск-сигналы: " + "; ".join(company.risk_review))
                    if company.credit_blocked:
                        st.caption("Автоматическое кредитное предложение приостановлено до проверки.")
                    if company.checks:
                        with st.expander("Что ещё проверить"):
                            for check in company.checks:
                                st.text(check)
                    company_contacts(company.inn, f"sector_{program.program_id}_{page}_{index}")


def _show_program(program):
    label, status = STAGES[program.stage]
    with st.container(border=True, key="sector_program_card"):
        st.html(f'<span class="event-status {status}">{label}</span>')
        st.header(program.title)
        opens = program.opens_at.astimezone(MOSCOW)
        closes = program.closes_at.astimezone(MOSCOW)
        st.caption(f"Приём заявок с {opens:%d.%m.%Y %H:%M} по {closes:%d.%m.%Y %H:%M} мск")
        st.link_button(program.source_name, str(program.source_url))
        if program.reason:
            st.text(program.reason)
        if program.stage == "open" and program.product:
            st.caption("Что обсудить с компанией")
            st.text(program.product)
    conditions, companies = st.columns([1, 1.25], gap="medium")
    with conditions:
        _show_conditions(program)
    with companies:
        _show_companies(program)


def show_sector_radar():
    with st.spinner("Загружаем отраслевые программы…"):
        try:
            programs = load_sector_programs()
        except DataUnavailable as exc:
            st.error(str(exc))
            return
    if not programs:
        with st.container(border=True, key="sector_empty"):
            st.markdown(":material/apartment:")
            st.subheader("Нет загруженных программ")
            st.info("Проверенных отраслевых программ пока нет.")
            if st.button("Перейти к рекомендациям", type="primary"):
                st.query_params["page"] = "recommendations"
                st.query_params.pop("program", None)
                st.rerun()
        return

    ordered = sorted(programs, key=lambda program: (program.stage != "open", program.opens_at, program.title))
    by_id = {program.program_id: program for program in ordered}
    requested = st.query_params.get("program")
    if requested and requested not in by_id:
        st.info("Выбранная программа больше не доступна. Ниже показана текущая программа.")
    selected = requested if requested in by_id else ordered[0].program_id
    if len(by_id) > 1:
        key = "sector_selected_program"
        if st.session_state.get(key) != selected:
            st.session_state[key] = selected

        def save_program():
            st.query_params["program"] = st.session_state[key]

        selected = st.selectbox("Программа", list(by_id), key=key, on_change=save_program,
                                format_func=lambda program_id: by_id[program_id].title)
    _show_program(by_id[selected])
