"""Poll publication changes and keep the open workspace current."""

import streamlit as st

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
VISIBLE_NOTICES = 8


@st.fragment(run_every="5s")
def notification_panel():
    cursor = st.session_state.get("studio_notice_cursor")
    try:
        notices = load_notifications(cursor or 0)
    except DataUnavailable as exc:
        st.caption(str(exc))
    else:
        incoming = {notice.id: notice for notice in notices if notice.id > (cursor or 0)}
        if incoming:
            recent = st.session_state.get("studio_recent_notices", [])
            st.session_state["studio_recent_notices"] = (
                recent + [incoming[key].model_dump(mode="json") for key in sorted(incoming)]
            )[-VISIBLE_NOTICES:]
            st.session_state["studio_notice_cursor"] = max(incoming)
            if cursor is not None:
                # The API commits each notification with the corresponding change in the feed.
                st.rerun()
        elif cursor is None:
            st.session_state["studio_notice_cursor"] = 0

    recent = st.session_state.get("studio_recent_notices", [])
    if not recent:
        return
    with st.expander("Уведомления"):
        for notice in reversed(recent):
            payload = notice["payload"]
            kind = notice["kind"]
            label = CHANGE_LABELS.get(kind, "Изменение сигнала")
            subject = payload.get("title") or payload.get("company_name")
            st.text(f"{label} · {subject}" if subject else label)
            if payload.get("reason"):
                st.caption(str(payload["reason"]))
            if kind in SECTOR_CHANGES and payload.get("program_id"):
                if st.button("Открыть программу", key=f"studio_notice_program_{notice['id']}"):
                    st.query_params.update(page="sector", program=payload["program_id"])
                    st.rerun()
