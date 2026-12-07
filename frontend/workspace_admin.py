"""Administrator views for the live moderation queue."""
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import streamlit as st

from frontend.company_card import expandable_card, source_link
from frontend.data_provider import AdminAccessRequired, DataUnavailable, admin_api, recommendation_api

ADMIN_PAGES = {
    "admin-queue": "Проверка событий", "admin-recheck": "Перепроверка",
    "admin-rules": "Правила", "admin-log": "Журнал",
}
HEADINGS = {
    "admin-queue": "Очередь проверки", "admin-recheck": "Перепроверка сигналов",
    "admin-rules": "Правила публикации", "admin-log": "Журнал решений",
}
OUTCOMES = {
    "review_published": "Сигнал опубликован", "review_withdrawn": "Сигнал снят",
    "reject": "Кандидат отклонён", "hold": "Оставлено на проверке", "keep": "Сигнал сохранён",
}
PAGE_SIZE = 20


def _access():
    if st.session_state.get("admin_token"):
        return st.session_state["admin_token"]
    with st.form("admin_access", clear_on_submit=True):
        token = st.text_input("Ключ администратора", type="password")
        enter = st.form_submit_button("Войти", type="primary")
    if enter:
        try:
            identity = admin_api("session", token.strip())
        except DataUnavailable as exc:
            st.error(str(exc))
        else:
            st.session_state.update(admin_token=token.strip(), admin_name=identity["name"])
            st.rerun()
    return None


def _logout():
    for key in ("admin_token", "admin_name", "admin_request", "admin_notice"):
        st.session_state.pop(key, None)


def _decision(token, path, version, actions):
    with st.form("review_" + path):
        action = st.selectbox("Решение", actions, format_func=actions.__getitem__)
        comment = st.text_area("Основание решения", max_chars=500)
        submit = st.form_submit_button("Сохранить решение", type="primary")
    if not submit:
        return
    if not comment.strip():
        st.error("Укажите основание решения.")
        return
    fields = {**version, "action": action, "comment": comment.strip()}
    previous = st.session_state.get("admin_request")
    request_id = previous[2] if previous and previous[:2] == (path, fields) else str(uuid4())
    st.session_state["admin_request"] = (path, fields, request_id)
    try:
        result = admin_api(path, token, payload={**fields, "request_id": request_id})
    except AdminAccessRequired:
        _logout()
        st.rerun()
    except DataUnavailable as exc:
        st.error(str(exc))
    else:
        st.session_state.pop("admin_request", None)
        st.session_state["admin_notice"] = OUTCOMES[result["outcome"]]
        st.rerun()


def _queue_title(row):
    return ((row["company"] or {}).get("name") or row["candidate"].get("company_name")
            or (row["source"] or {}).get("name") or row["document_id"])


def _queue_row(token, row):
    candidate, source = row["candidate"], row["source"] or {}
    company = row["company"] or {}
    reference = row["reference"]
    with st.container(key="admin_case"):
        st.subheader(_queue_title(row))
        if candidate.get("inn"):
            details = [f"ИНН {candidate['inn']}", company.get("region"), company.get("category")]
            if not company:
                details.append("Запись в реестре МСП не найдена")
            st.caption(" · ".join(filter(None, details)))
        if row["outcome"] == "winner_conflict":
            st.warning("Документы этой ревизии указывают разных победителей.")
        if row["last_action"] == "hold":
            st.caption(OUTCOMES["hold"])
        st.text(candidate["reason"])
        if candidate.get("description"):
            st.text(candidate["description"])
        if candidate.get("evidence"):
            with st.container(key="admin_doc_original"):
                st.caption("Цитата из документа")
                st.text(candidate["evidence"])
        if source.get("url"):
            source_link("Открыть исходный документ", source["url"])
        actions = {"hold": "Оставить на проверке", "reject": "Отклонить кандидата"}
        if company and all(candidate.get(key) for key in ("event_key", "event_type", "description", "evidence")):
            actions["approve"] = "Подтвердить и опубликовать"
        else:
            st.caption("Для публикации нужны запись в реестре, тип события, описание и цитата.")
        _decision(token, f"candidates/{reference}/review", {"processed_at": row["processed_at"]}, actions)


def _signal_row(token, row):
    event = row["event"]
    panel = expandable_card(event["company_name"], f"admin_signal_{row['event_id']}")
    if not panel.open:
        return
    with panel:
        st.caption(f"ИНН {event['inn']} · Ревизия {row['revision']}")
        st.text(event["description"])
        for evidence in row["evidence"] or []:
            st.text(evidence["quote"])
        for source in event["sources"]:
            source_link(source["name"], source["url"])
        actions = {"hold": "Оставить на проверке", "keep": "Сохранить сигнал", "withdraw": "Снять сигнал"}
        if row["last_action"]:
            st.caption(OUTCOMES[row["last_action"]])
        if row["last_action"] == "keep":
            actions = {"withdraw": actions["withdraw"]}
        _decision(token, f"signals/{row['event_id']}/review", {"revision": row["revision"]}, actions)


def _journal_row(row):
    when = datetime.fromisoformat(row["created_at"]).astimezone(ZoneInfo("Europe/Moscow"))
    with st.container(border=True):
        st.subheader(row["title"])
        st.caption(f"{row['actor_name']} · {when:%d.%m.%Y %H:%M} мск")
        st.text(OUTCOMES[row["outcome"]])
        st.text(row["comment"])


def _rules():
    catalog = recommendation_api("/api/trigger-catalog")
    if not catalog["rules"]:
        st.info("Опубликованных правил пока нет.")
        return
    st.caption("По этим правилам FactScope подбирает продукты и определяет риски при публикации.")
    for rule in catalog["rules"]:
        panel = expandable_card(rule["name"], f"admin_rule_{rule['id']}")
        if panel.open:
            with panel:
                if rule.get("product"):
                    st.text(rule["product"])
                st.caption(rule["id"])


def _show_list(page, token):
    view, empty = {
        "admin-queue": ("queue", "Событий на проверке пока нет."),
        "admin-recheck": ("signals", "Опубликованных сигналов пока нет."),
        "admin-log": ("journal", "Решений пока нет."),
    }[page]
    page_key = "admin_page_" + view
    index = st.session_state.get(page_key, 0)
    rows = admin_api("reviews/" + view, token, params={"limit": PAGE_SIZE + 1, "offset": index * PAGE_SIZE})
    if not rows and index:
        st.session_state[page_key] = index - 1
        st.rerun()
    if not rows:
        st.info(empty)
        return
    if view == "queue":
        cases = {row["reference"]: row for row in rows[:PAGE_SIZE]}
        with st.container(horizontal=True, key="admin_queue_layout"):
            with st.container(border=True, key="admin_queue_list"):
                selected = st.radio("Спорные события", list(cases), key=f"admin_queue_pick_{index}",
                                    format_func=lambda ref: _queue_title(cases[ref]))
            _queue_row(token, cases[selected])
    else:
        for row in rows[:PAGE_SIZE]:
            if view == "journal":
                _journal_row(row)
            else:
                _signal_row(token, row)
    previous, following = st.columns(2)
    if previous.button("Предыдущая страница", disabled=index == 0, key=f"{page}_prev"):
        st.session_state[page_key] = index - 1
        st.rerun()
    if following.button("Следующая страница", disabled=len(rows) <= PAGE_SIZE, key=f"{page}_next"):
        st.session_state[page_key] = index + 1
        st.rerun()


def show_admin(page):
    st.title(HEADINGS[page])
    token = _access()
    if not token:
        return
    name, controls = st.columns([3, 2], vertical_alignment="center")
    name.caption(st.session_state["admin_name"])
    with controls:
        refresh, exit_button = st.columns(2)
        refresh.button("Обновить", key="admin_refresh")
        exit_button.button("Выйти", on_click=_logout, key="admin_logout")
    if notice := st.session_state.pop("admin_notice", None):
        st.success(notice)
    with st.spinner("Загружаем данные кабинета…"):
        try:
            if page == "admin-rules":
                admin_api("session", token)
                _rules()
            else:
                _show_list(page, token)
        except AdminAccessRequired:
            _logout()
            st.rerun()
        except DataUnavailable as exc:
            st.error(str(exc))
