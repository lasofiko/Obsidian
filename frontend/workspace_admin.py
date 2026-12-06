"""V5 administrator walkthrough on isolated training records."""

from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

import streamlit as st

from frontend.company_card import expandable_card, source_link
from frontend.data_provider import DataUnavailable, load_candidates, load_notifications

ADMIN_PAGES = {
    "admin-queue": "Проверка событий", "admin-recheck": "Перепроверка",
    "admin-rules": "Правила", "admin-log": "Журнал",
}
QUEUE_ACTIONS = {"approved": "Подтвердить", "rejected": "Отклонить", "held": "Оставить на проверке"}
RECHECK_ACTIONS = {"withdrawn": "Подтвердить отмену", "kept": "Сохранить сигнал", "held": "Оставить на проверке"}
OUTCOMES = {"approved": "Событие появилось в учебной ленте.", "rejected": "Учебное событие отклонено.",
            "withdrawn": "Рекомендация снята из учебной ленты.", "kept": "Сигнал сохранён в учебной ленте.",
            "held": "Решение отложено для дополнительной проверки."}
RULE_CASES = (
    ("Обеспечение требуется", "Победитель обязан предоставить обеспечение исполнения.",
     True, "Гарантия исполнения контракта"),
    ("Обеспечение не требуется", "Обеспечение исполнения контракта не предусмотрено.",
     False, "Правило не срабатывает"),
    ("Условия неизвестны", "В документе отсутствует информация об обеспечении.",
     None, "Требуется проверка"),
)


def _record(subject, decision, comment=""):
    journal = st.session_state.setdefault("v5_admin_journal", [])
    journal.insert(0, (datetime.now(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M мск"),
                       subject, decision, comment))


def _document(title, context, quote):
    with st.container(border=True, key=f"admin_doc_{title}"):
        st.subheader(title)
        st.caption(context)
        st.html(f'<blockquote class="studio-quote">{escape(quote)}</blockquote>')
        with st.expander("Посмотреть учебный документ"):
            st.text(quote)


def _decision(key, company, confirm, actions):
    outcome = st.session_state.get(key)
    if outcome and outcome != "held":
        st.success(OUTCOMES[outcome])
        return
    if outcome == "held":
        st.info(OUTCOMES[outcome])
    with st.form(key + "_form"):
        checked = st.checkbox(confirm)
        comment = st.text_area("Комментарий к решению", max_chars=500, placeholder="Укажите, что подтверждает решение")
        columns = st.columns(len(actions))
        decision = None
        for index, (column, (value, title)) in enumerate(zip(columns, actions.items())):
            if column.form_submit_button(title, type="primary" if index == 0 else "secondary"):
                decision = value
    if not decision:
        return
    if (key == "v5_admin_revision" or decision == "approved") and not checked:
        st.error("Отметьте, что сверили сведения в документах.")
        return
    if (key == "v5_admin_revision" or decision != "approved") and not comment.strip():
        st.error("Укажите основание решения.")
        return
    st.session_state[key] = decision
    _record(company, OUTCOMES[decision], comment.strip())
    st.rerun()


def _queue():
    left, main = st.columns([1, 3], gap="medium")
    with left, st.container(border=True, key="admin_queue_list"):
        st.subheader("Спорные события")
        st.text("ООО «Демо Кафе»")
        st.caption("Открытие новой торговой точки")
    with main, st.container(border=True, key="admin_queue_panel"):
        st.header("ООО «Демо Кафе»")
        st.caption("Учебный ИНН 9900000006 · Торговый эквайринг")
        first, second = st.columns(2)
        with first:
            _document("Исходное сообщение", "Учебная новость · 02.12.2026",
                      "Компания «Демо Кафе» планирует открыть новую торговую точку.")
        with second:
            _document("Уточняющий документ", "Учебное подтверждение · 06.12.2026",
                      "ООО «Демо Кафе», ИНН 9900000006, открыло новую торговую точку.")
        _decision("v5_admin_queue", "Демо Кафе", "Я сверил ИНН, роль компании и факт открытия", QUEUE_ACTIONS)


def _recheck():
    with st.container(border=True):
        st.header("ООО «Демо Монтаж»")
        st.caption("Закупка УЧ-2026-03 · Лот 01 · Учебный ИНН 9900000003")
        old, new = st.columns(2)
        with old:
            _document("Версия 1 · действовавшая", "04.12.2026 · Лот 01",
                      "Победителем признано ООО «Демо Монтаж». Требуется обеспечение исполнения контракта.")
        with new:
            _document("Версия 2 · поступила", "06.12.2026 · Лот 01",
                      "Результат определения победителя по лоту 01 отменён.")
        st.info("Если подтвердить отмену, гарантия исполнения контракта исчезнет из учебной ленты.")
        _decision("v5_admin_revision", "Демо Монтаж", "Номер закупки и лот в обеих версиях совпадают", RECHECK_ACTIONS)


def _practice_feed():
    with st.expander("Учебная лента менеджера"):
        if st.session_state.get("v5_admin_queue") == "approved":
            st.text("ООО «Демо Кафе» · Торговый эквайринг")
        if st.session_state.get("v5_admin_revision") == "withdrawn":
            st.caption("Сигнал ООО «Демо Монтаж» снят.")
        else:
            st.text("ООО «Демо Монтаж» · Гарантия исполнения контракта")


def _rules():
    with st.container(border=True):
        st.header("Победа в тендере с обеспечением исполнения")
        st.caption("Условие учебного правила — победа подтверждена и обеспечение прямо требуется.")
        if st.button("Прогнать 3 документа", key="v5_admin_test", type="primary"):
            st.session_state["v5_admin_tested"] = True
        tested = st.session_state.get("v5_admin_tested", False)
        for col, (title, quote, security, expected) in zip(st.columns(3), RULE_CASES):
            with col, st.container(border=True):
                st.subheader(title)
                st.html(f'<blockquote class="studio-quote">{escape(quote)}</blockquote>')
                st.caption("Ожидаемый результат · " + expected)
                if tested:
                    result = {True: "Гарантия исполнения контракта", False: "Правило не срабатывает",
                              None: "Требуется проверка"}[security]
                    st.text("Результат · " + result)
        enabled = st.session_state.get("v5_admin_enabled", False)
        if st.button("Включить учебное правило", disabled=not tested or enabled, key="v5_admin_enable"):
            st.session_state["v5_admin_enabled"] = True
            _record("Обеспечение исполнения", "Учебное правило включено.")
            st.rerun()
        if enabled:
            st.success("Учебное правило включено.")


def _journal():
    entries = st.session_state.get("v5_admin_journal", [])
    if not entries:
        st.info("Пока нет решений. Они появятся после работы с учебными документами.")
    for when, subject, decision, comment in entries:
        with st.container(border=True):
            st.caption(when)
            st.subheader(subject)
            st.text(decision)
            if comment:
                st.text(comment)


def _published_activity(page):
    panel = st.expander("Данные из рабочего API", on_change="rerun", key=f"live_{page}")
    if not panel.open:
        return
    with panel:
        try:
            if page == "admin-queue":
                items = [(row.get("candidate") or {}, row.get("source") or {}) for row in load_candidates()
                         if (row.get("candidate") or {}).get("status") == "unverified"
                         or row.get("outcome") == "winner_conflict"]
                if not items:
                    st.info("Событий на проверке пока нет.")
                for index, (candidate, source) in enumerate(items[:20]):
                    title = candidate.get("company_name") or source.get("name") or "Компания не установлена"
                    card = expandable_card(title, f"v5_candidate_{index}")
                    if card.open:
                        with card:
                            st.text(candidate["reason"])
                            if source.get("url"):
                                source_link("Открыть источник", source["url"])
            else:
                kinds = {"cancelled": "Сигнал снят", "winner_conflict": "Конфликт сведений",
                         "updated": "Сигнал обновлён", "published": "Сигнал опубликован"}
                notices = [notice for notice in load_notifications(0) if notice.kind in kinds
                           and (page == "admin-log" or notice.kind != "published")]
                if not notices:
                    st.info("Изменений пока нет.")
                for notice in reversed(notices):
                    subject = notice.payload.get("company_name") or notice.payload.get("reason")
                    st.text(" · ".join(filter(None, (kinds[notice.kind], subject))))
        except DataUnavailable as exc:
            st.warning(str(exc))


def show_admin(page):
    titles = {"admin-queue": "Очередь проверки", "admin-recheck": "Перепроверка сигналов",
              "admin-rules": "Тестирование правил", "admin-log": "Журнал решений"}
    descriptions = {
        "admin-queue": "Подтвердите принадлежность события компании перед публикацией.",
        "admin-recheck": "Сопоставьте версии документа и проверьте, действует ли сигнал.",
        "admin-rules": "Проверьте, как правило работает на документах с разными условиями.",
        "admin-log": "Решения по учебным событиям и правилам.",
    }
    with st.container(key="v5_admin_head"):
        st.html('<p class="v5-admin-eyebrow">Рабочее пространство администратора</p>')
        st.title(titles[page])
        st.caption(descriptions[page])
    st.html('<p class="v5-admin-notice" role="note">Учебные документы и решения. '
            'Изменения действуют только в текущей сессии.</p>')
    with st.container(key="v5_admin"):
        {"admin-queue": _queue, "admin-recheck": _recheck,
         "admin-rules": _rules, "admin-log": _journal}[page]()
        if page in ("admin-queue", "admin-recheck"):
            _practice_feed()
        if page != "admin-rules":
            _published_activity(page)
