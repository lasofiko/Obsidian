"""Workspace inbox for changes to published signals and support programs."""

from html import escape

import streamlit as st

from frontend.company_card import format_date, safe_source
from frontend.data_provider import DataUnavailable, load_notifications

CHANGE_LABELS = {
    "published": "Новый сигнал",
    "updated": "Сигнал обновлён",
    "cancelled": "Сигнал отозван",
    "winner_conflict": "Сигнал снят до проверки",
    "review_published": "Сигнал подтверждён администратором",
    "review_withdrawn": "Сигнал снят администратором",
    "no_matching_rule": "Рекомендация снята",
    "rules_reapplied": "Рекомендации пересчитаны",
    "sector_opened": "Начался приём заявок",
    "sector_closed": "Подборка по программе снята",
}
SECTOR_CHANGES = {"sector_opened", "sector_closed"}
WITHDRAWN_CHANGES = {"cancelled", "winner_conflict", "no_matching_rule", "review_withdrawn"}
API_PAGE_SIZE = 100
PANEL_PAGE_SIZE = 8
INBOX_KEY = "studio_notification_bell"
DETAIL_KEY = "studio_notice_detail"
READ_KEY = "studio_read_notices"
PREVIEW_PAGE_KEY = "studio_notice_page"


def _poll():
    notices = st.session_state.setdefault("studio_notices", {})
    cursor = st.session_state.get("studio_notice_cursor", 0)
    initial = not st.session_state.get("studio_notice_history_loaded", False)
    for _ in range(3 if initial else 1):
        try:
            batch = load_notifications(cursor)
        except DataUnavailable:
            return False
        for notice in batch:
            if notice.id > cursor:
                notices[notice.id] = notice
        newest = max((notice.id for notice in batch), default=cursor)
        st.session_state["studio_notice_cursor"] = newest
        if not initial and newest > cursor:
            st.session_state["studio_notice_workspace_dirty"] = True
        if len(batch) < API_PAGE_SIZE or newest <= cursor:
            st.session_state["studio_notice_history_loaded"] = True
            return True
        cursor = newest
    return True


def _notice_text(notice, previous):
    payload = notice.payload
    kind = CHANGE_LABELS.get(notice.kind, "Изменение сигнала")
    subject = payload.get("title") or payload.get("company_name")
    if not subject and previous:
        subject = previous.payload.get("company_name")
    return kind, str(subject) if subject else ""


def _set_detail(notice_id):
    st.session_state[DETAIL_KEY] = notice_id
    if notice_id is not None:
        st.session_state.setdefault(READ_KEY, set()).add(notice_id)


def _close_details():
    if not st.session_state.get(INBOX_KEY):
        _set_detail(None)


def _open_destination(notice):
    st.session_state[INBOX_KEY] = False
    st.session_state["studio_notice_navigate"] = True
    _set_detail(None)
    for key in ("assistant", "selected", "program"):
        st.query_params.pop(key, None)
    if notice.kind in SECTOR_CHANGES:
        st.query_params.update(page="sector", program=notice.payload["program_id"])
    else:
        st.session_state["studio_notice_event_link"] = True
        st.query_params.update(page="feed", selected=f"event:{notice.event_id}")


def _mark_all_read():
    st.session_state[READ_KEY] = set(st.session_state["studio_notices"])


def _move_page(step):
    st.session_state[PREVIEW_PAGE_KEY] = st.session_state.get(PREVIEW_PAGE_KEY, 0) + step


def _sources(payload):
    links = {}
    if source := safe_source(payload.get("source_url")):
        links[source] = "Первоисточник"
    for source in payload.get("sources") or ():
        if isinstance(source, dict) and (url := safe_source(source.get("url"))):
            links[url] = str(source.get("name") or "Первоисточник")
    for url, name in links.items():
        st.link_button(name, url)


def _show_detail(notice, previous):
    kind, subject = _notice_text(notice, previous)
    payload = notice.payload
    st.button("К уведомлениям", key="notification_back", icon=":material/arrow_back:",
              type="tertiary", on_click=_set_detail, args=(None,))
    if subject:
        st.caption(kind)
    st.html(f'<h3 class="notification-title">{escape(subject or kind)}</h3>')
    meta = []
    inn = payload.get("inn") or (previous.payload.get("inn") if previous else None)
    if inn:
        meta.append(f"ИНН {inn}")
    if payload.get("event_date"):
        meta.append(f"Дата события {format_date(payload['event_date'])}")
    if payload.get("region"):
        meta.append(str(payload["region"]))
    if meta:
        st.caption(" · ".join(meta))
    if payload.get("reason"):
        st.text(str(payload["reason"]))
    if payload.get("description") and payload["description"] != payload.get("reason"):
        st.text(str(payload["description"]))
    if payload.get("inns"):
        st.text("ИНН в документах · " + ", ".join(map(str, payload["inns"])))
    if payload.get("matched_count") is not None:
        st.caption(f"Компаний в подборке · {payload['matched_count']}")
    for trigger in payload.get("triggers") or ():
        if not isinstance(trigger, dict):
            continue
        if trigger.get("product"):
            status = "Риск-сигнал" if trigger.get("type") == "risk" else "Рекомендация"
            if trigger.get("blocked"):
                status = "Рекомендация приостановлена"
            st.caption(f"{status} · {trigger['product']}")
        if trigger.get("reason"):
            st.text(str(trigger["reason"]))
    for proof in payload.get("evidence") or ():
        if isinstance(proof, dict) and proof.get("quote"):
            st.html(f'<blockquote class="studio-quote">{escape(str(proof["quote"]))}</blockquote>')
    _sources(payload)
    if notice.kind in SECTOR_CHANGES:
        if payload.get("program_id"):
            st.button("Открыть программу", key="notification_open_program", width="stretch",
                      on_click=_open_destination, args=(notice,))
    elif notice.kind in WITHDRAWN_CHANGES:
        st.caption("Карточка снята с публикации.")
    else:
        st.button("Открыть карточку события", key="notification_open_event", width="stretch",
                  on_click=_open_destination, args=(notice,))


def _history_context(notices):
    previous_by_event = {}
    context = {}
    for notice in notices.values():
        context[notice.id] = previous_by_event.get(notice.event_id)
        if notice.payload.get("company_name"):
            previous_by_event[notice.event_id] = notice
    return context


def _show_inbox(notices, read, available):
    with st.container(key="studio_inbox_content"):
        if selected := notices.get(st.session_state.get(DETAIL_KEY)):
            _show_detail(selected, _history_context(notices)[selected.id])
            return

        with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
            st.html('<h3 class="notification-title">Уведомления</h3>')
            if st.session_state.get("studio_notice_history_loaded") and len(read) < len(notices):
                st.button("Отметить все", key="notification_mark_all", type="tertiary",
                          help="Отметить все уведомления как прочитанные", on_click=_mark_all_read)
        if not available:
            st.caption("Автообновление недоступно. Уведомления загрузятся при восстановлении связи.")
        elif not st.session_state.get("studio_notice_history_loaded"):
            st.caption("Загружается история уведомлений…")
        if not notices:
            if available and st.session_state.get("studio_notice_history_loaded"):
                st.caption("Уведомлений пока нет.")
            return

        context = _history_context(notices)
        ordered = list(reversed(notices.values()))
        pages = (len(ordered) - 1) // PANEL_PAGE_SIZE + 1
        page = min(st.session_state.get(PREVIEW_PAGE_KEY, 0), pages - 1)
        with st.container(key="studio_notice_list"):
            for notice in ordered[page * PANEL_PAGE_SIZE:(page + 1) * PANEL_PAGE_SIZE]:
                kind, subject = _notice_text(notice, context[notice.id])
                line = f"{kind} · {subject}" if subject else kind
                unread = notice.id not in read
                icon = ":material/radio_button_checked:" if unread else ":material/chevron_right:"
                state = "unread" if unread else "read"
                st.button(line, key=f"notification_{state}_{notice.id}", type="tertiary", icon=icon,
                          width="stretch", on_click=_set_detail, args=(notice.id,))

        if pages > 1:
            with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
                st.button("Новее", key="notification_newer", type="tertiary", disabled=page == 0,
                          on_click=_move_page, args=(-1,))
                st.caption(f"{page + 1} из {pages}")
                st.button("Раньше", key="notification_older", type="tertiary", disabled=page >= pages - 1,
                          on_click=_move_page, args=(1,))


@st.fragment(run_every="5s")
def notification_panel():
    if st.session_state.pop("studio_notice_navigate", False):
        st.rerun()
    available = _poll()
    notices = st.session_state["studio_notices"]
    read = st.session_state.get(READ_KEY, set())
    unread = len(notices.keys() - read)
    if (st.session_state.get("studio_notice_workspace_dirty")
        and not st.session_state.get(INBOX_KEY)
        and not st.session_state.get("factscope_ai_open")):
        # The API commits each notification with the corresponding change in the feed.
        st.session_state["studio_notice_workspace_dirty"] = False
        st.rerun()

    with st.container(key="studio_inbox", width="content"):
        inbox = st.popover("Уведомления", key=INBOX_KEY, icon=":material/notifications:", on_change=_close_details)
        if unread:
            count = "99+" if unread > 99 else str(unread)
            st.html(f'<span class="notification-count" aria-hidden="true">{count}</span>')
        if inbox.open:
            with inbox:
                _show_inbox(notices, read, available)
