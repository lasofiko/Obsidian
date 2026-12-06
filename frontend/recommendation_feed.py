"""Server-ranked recommendation feed in the FactScope workspace."""
from functools import partial
from html import escape

import streamlit as st

from frontend.company_card import (company_facts, expandable_card, format_date, industry_label,
                                   show_evidence, source_link)
from frontend.data_provider import DataUnavailable, ManagerAccessRequired, RecommendationPageChanged, recommendation_api
from frontend.factscope_ai import agent_dialog
from frontend.workspace_cards import view_mode, workspace_summary

VIEWS = {"recommended": "Для вас", "urgent": "Срочные возможности", "new": "Новые события",
         "complex": "Комплексные возможности", "favorite": "Избранное", "working": "В работе",
         "review": "Требуют проверки", "risk": "Риск-события"}
SORT = {"relevance": "По приоритету", "date": "По дате события", "confidence": "По достоверности",
        "amount": "По сумме контракта"}
FACTORS = {"product": "Релевантность продукта", "significance": "Значимость события", "recency": "Актуальность",
           "evidence": "Достоверность", "preference": "Соответствие профилю", "potential": "Коммерческий потенциал",
           "independence": "Независимые сигналы"}
REASONS = {"industry": "Неинтересная отрасль", "product": "Неподходящий продукт", "outdated": "Неактуальное событие",
           "unreliable": "Недостоверная информация", "already_working": "Компания уже в работе",
           "insufficient": "Недостаточно данных", "other": "Другое"}
STAGES = {"verified": "Событие подтверждено", "completed": "Состоялось", "in_progress": "В процессе",
          "published": "Опубликовано", "planned": "Запланировано", "announced": "Объявлено",
          "review": "Требует проверки", "cancelled": "Отменено"}
PREFERENCES = {"industries": "Отрасли", "products": "Банковские продукты", "regions": "Регионы",
               "categories": "Категории МСП", "event_types": "Типы событий"}

# Native links support keyboard navigation and open in a separate tab. Report the browser click
# back to Streamlit without exposing a manager token to the browser or the external site.
tracked_link = st.components.v2.component(
    "factscope.evidence_link",
    html='<a target="_blank" rel="noopener noreferrer">Открыть первоисточник</a>',
    css="a{display:inline-block;color:var(--ink,var(--st-text-color));text-decoration:underline;padding:.45rem 0}"
        "a:focus-visible{outline:2px solid #ff6200;outline-offset:3px}",
    js="""export default function({data, parentElement, setTriggerValue}) {
        const link = parentElement.querySelector("a");
        link.href = data.url;
        link.onclick = () => setTriggerValue("clicked", true);
        link.onauxclick = event => { if (event.button === 1) setTriggerValue("clicked", true); };
    }""",
)


def _token():
    return st.session_state.get("rec_token")


def _call(path, **kwargs):
    return recommendation_api(path, token=_token(), **kwargs)


def _reset_pages():
    st.session_state.pop("rec_cursors", None)
    st.session_state.pop("rec_signature", None)


def _logout():
    for key in list(st.session_state):
        if str(key).startswith(("rec_", "factscope_ai_")):
            del st.session_state[key]


def _pick_featured(trigger_id):
    st.session_state["rec_trigger"] = trigger_id
    st.session_state["rec_view"] = "recommended"
    st.session_state["rec_filters"] = {}
    st.session_state["rec_filter_generation"] = st.session_state.get("rec_filter_generation", 0) + 1
    _reset_pages()


def open_catalog_rule(trigger_id, kind):
    if kind == "risk":
        applied = {**st.session_state.get("studio_applied_filters", {}), "rule_id": trigger_id}
        st.session_state["studio_applied_filters"] = applied
        st.session_state["studio_filter_rule_id"] = trigger_id
        st.session_state.pop("studio_status", None)
        st.session_state["studio_status_value"] = "all"
        st.query_params["page"] = "feed"
    else:
        _pick_featured(trigger_id)
        st.query_params["page"] = "recommendations"
    st.query_params.pop("selected", None)
    st.query_params.pop("assistant", None)


def _set_action(event_id, action, *, active=True, reason=None, quiet=False):
    if not _token():
        return False
    try:
        _call(f"/api/recommendations/{event_id}/interaction", method="PUT",
              payload={"action": action, "active": active, "reason": reason})
    except DataUnavailable as exc:
        if not quiet:
            st.error(str(exc))
        return False
    return True


def _login():
    st.caption("Ключ доступа выдаёт администратор FactScope.")
    with st.form("rec_login", clear_on_submit=True):
        token = st.text_input("Ключ менеджера", type="password", max_chars=64)
        submit = st.form_submit_button("Войти", type="primary")
    if not submit or not token.strip():
        return
    try:
        manager = recommendation_api("/api/recommendation-manager/login", method="POST", token=token.strip())
    except DataUnavailable as exc:
        st.error(str(exc))
    else:
        _logout()
        st.session_state["rec_token"] = token.strip()
        st.session_state["rec_manager"] = manager["name"]
        st.session_state["rec_preferences"] = manager["preferences"]
        st.session_state["rec_resume_preferences"] = True
        st.rerun()


@st.dialog("Мои предпочтения", width="large")
def _preferences(options, label):
    with st.container(key="rec_preferences_drawer"):
        if _token():
            _preference_fields(options, label)
        else:
            st.info("Войдите, чтобы сохранить предпочтения и действия с рекомендациями.")
            _login()


def _preference_fields(options, label):
    st.html('<p class="v5-panel-intro">Выберите отрасли, продукты и регионы. '
            'Пустое поле учитывает все значения.</p>')
    st.text(st.session_state.get("rec_manager", "Менеджер"))
    preferred = st.session_state.get("rec_preferences", {})
    generation = st.session_state.get("rec_preferences_generation", 0)
    with st.form(f"rec_preferences_form_{generation}"):
        values = {}
        for key, title in PREFERENCES.items():
            supplied = options.get(key) or []
            chosen = preferred.get(key, [])
            choices = sorted(set(supplied) | set(chosen))
            formatter = {"products": lambda value: options.get("products", {}).get(value, value),
                         "event_types": label, "industries": industry_label}.get(key, str)
            values[key] = st.multiselect(title, choices, default=chosen, format_func=formatter,
                                         placeholder="Выберите значения" if choices else "Нет доступных значений")
        values["min_score"] = st.slider("Минимальный приоритет", 0, 100, preferred.get("min_score", 0))
        values["show_risk"] = st.toggle("Показывать возможности с некритическими рисками",
                                       value=preferred.get("show_risk", True))
        save, clear = st.columns(2)
        submit = save.form_submit_button("Сохранить", type="primary", width="stretch")
        reset = clear.form_submit_button("Сбросить", width="stretch")
    if submit or reset:
        try:
            st.session_state["rec_preferences"] = _call("/api/recommendation-manager/preferences",
                                                        method="PUT", payload={} if reset else values)
        except DataUnavailable as exc:
            st.error(str(exc))
        else:
            st.session_state["rec_preferences_generation"] = generation + 1
            _reset_pages()
            st.rerun()
    if st.button("Выйти", key="rec_logout"):
        _logout()
        st.rerun()


def workspace_actions(label, options=None, *, open_assistant=False):
    with st.container(horizontal=True, gap="small", key="v5_page_actions"):
        if options is None and _token():
            try:
                options = _call("/api/recommendations/filters")
            except DataUnavailable as exc:
                st.caption(str(exc))
        preferences = st.button("Мои предпочтения", icon=":material/tune:", key="rec_open_preferences")
        assistant = st.button("FactScope AI", icon=":material/auto_awesome:", key="recommendations_ai")
        if preferences or st.session_state.pop("rec_resume_preferences", False):
            st.query_params.pop("assistant", None)
            _preferences(options or {}, label)
        elif assistant or open_assistant:
            agent_dialog()


def show_featured(items, *, catalog=False):
    if not items:
        return
    with st.container(horizontal=True, gap="small", key="v5_featured_heading"):
        st.subheader("Приоритетные направления ПСБ" if catalog else "Актуальные триггеры ПСБ")
        if not catalog:
            st.button("Все триггеры →", key="rec_open_catalog", type="tertiary",
                      on_click=_open_catalog)
    with st.container(horizontal=True, gap="small", key="v5_featured"):
        for item in items:
            trigger_id = item["trigger_id"]
            with st.container(border=True, key=f"rec_featured_{trigger_id}"):
                info, count = st.columns([3, 1], gap="small", vertical_alignment="center")
                with info:
                    st.button(item["name"], icon=":material/bolt:",
                              key=f"rec_pick_{trigger_id}", type="tertiary", help=item["reason"],
                              on_click=open_catalog_rule if catalog else _pick_featured,
                              args=(trigger_id, "product") if catalog else (trigger_id,))
                    st.caption(item["product"])
                with count:
                    st.metric("Компании", item["companies"], label_visibility="collapsed")
                    st.caption("комп.")
                if item.get("ends_on") or item.get("new_events") is not None or item.get("source_url"):
                    with st.expander("Об актуальности"):
                        st.text(item["reason"])
                        counts = f"Актуальных событий · {item['events']}"
                        if item.get("new_events") is not None:
                            counts += f" · Новых {item['new_events']}"
                        st.caption(counts)
                        if item.get("ends_on"):
                            st.caption(f"Актуально до {format_date(item['ends_on'])}")
                        if item.get("source_url"):
                            source_link("Основание актуальности", item["source_url"])


def _open_catalog():
    st.query_params["page"] = "triggers"
    st.query_params.pop("assistant", None)

FILTER_SELECTS = {
    "region": ("regions", "Регион"), "industry": ("industries", "Отрасль"),
    "category": ("categories", "Категория МСП"), "event_type": ("event_types", "Тип события"),
    "trigger_id": ("triggers", "Триггер"), "product": ("products", "Банковский продукт"),
    "source": ("sources", "Источник"),
}


def _filter_select(options, label, key, value, *, quick=False, disabled=False, on_change=None):
    option, title = FILTER_SELECTS[key]
    choices = options.get(option) or []
    keys = [None, *choices]
    formatter = (lambda value: choices.get(value, value)) if isinstance(choices, dict) else {
        "event_type": label, "industry": industry_label,
    }.get(key, str)
    return st.selectbox(title, keys, index=keys.index(value) if value in keys else 0,
                        format_func=lambda value: formatter(value) if value is not None else "Все",
                        placeholder=title if quick else "Все",
                        key=f"rec_quick_{key}" if quick else None, disabled=disabled,
                        label_visibility="collapsed" if quick else "visible", on_change=on_change)


def _set_quick_filter(key):
    active = dict(st.session_state.get("rec_filters", {}))
    value = st.session_state[f"rec_quick_{key}"]
    if isinstance(value, str):
        value = value.strip()
    if value:
        active[key] = value
    else:
        active.pop(key, None)
    st.session_state["rec_filters"] = active


def _clear_filters():
    st.session_state["rec_filters"] = {}
    st.session_state["rec_filter_generation"] = st.session_state.get("rec_filter_generation", 0) + 1
    _reset_pages()


@st.dialog("Все фильтры", width="large")
def _filter_dialog(options, label, featured):
    active = st.session_state.get("rec_filters", {})
    generation = st.session_state.get("rec_filter_generation", 0)
    with st.container(key="v5_filter_drawer"):
        st.caption("Параметры применяются вместе. Выбранные условия видны в ленте.")
        with st.form(f"rec_filter_form_{generation}", border=False):
            values = {}
            st.subheader("Компания")
            for column, keys in zip(st.columns(2), (("region", "category"), ("industry",))):
                with column:
                    for key in keys:
                        values[key] = _filter_select(options, label, key, active.get(key))
            st.subheader("Событие и продукт")
            for column, keys in zip(st.columns(2), (("product", "source", "event_type"), ("trigger_id",))):
                with column:
                    for key in keys:
                        values[key] = _filter_select(options, label, key,
                                                     featured if key == "trigger_id" and featured else active.get(key),
                                                     disabled=key == "trigger_id" and bool(featured))
            left, right = st.columns(2)
            values["date_from"] = left.date_input("С даты события", value=active.get("date_from"), format="DD.MM.YYYY")
            values["date_to"] = right.date_input("По дату события", value=active.get("date_to"), format="DD.MM.YYYY")
            left, right = st.columns(2)
            values["min_amount"] = left.number_input("Сумма от, ₽", min_value=0, value=active.get("min_amount"), step=1000)
            values["max_amount"] = right.number_input("Сумма до, ₽", min_value=0, value=active.get("max_amount"), step=1000)
            for key, title, labels in (
                ("has_risk", "Риск-события", {None: "Все", True: "Есть", False: "Нет в данных ленты"}),
                ("identification", "Идентификация", {None: "Все", "matched": "Сверено по ИНН", "unconfirmed": "Не подтверждено"}),
                ("work_status", "Статус работы", {None: "Все", "working": "В работе", "available": "Доступно"}),
            ):
                values[key] = st.selectbox(title, list(labels), index=list(labels).index(active.get(key)),
                                           format_func=labels.__getitem__)
            st.subheader("Приоритет и достоверность")
            values["min_score"] = st.slider("Минимальный приоритет", 0, 100, active.get("min_score", 0))
            values["min_confidence"] = st.slider("Минимальная достоверность", 0, 100, active.get("min_confidence", 0))
            clear, apply = st.columns(2)
            reset = clear.form_submit_button("Сбросить", width="stretch")
            submit = apply.form_submit_button("Применить", type="primary", width="stretch")
        if reset:
            _clear_filters()
            st.rerun()
        if submit:
            if values["date_from"] and values["date_to"] and values["date_from"] > values["date_to"]:
                st.error("Начало периода позже окончания.")
                return
            if values["min_amount"] is not None and values["max_amount"] is not None and values["min_amount"] > values["max_amount"]:
                st.error("Минимальная сумма выше максимальной.")
                return
            saved = {key: value for key, value in values.items()
                     if value is not None and (key not in {"min_score", "min_confidence"} or value > 0)}
            if active.get("search"):
                saved["search"] = active["search"]
            st.session_state["rec_filters"] = saved
            st.rerun()


def _toolbar(options, label, featured):
    active = st.session_state.get("rec_filters", {})
    for key in ("search", "region", "industry"):
        st.session_state[f"rec_quick_{key}"] = active.get(key, "" if key == "search" else None)
    with st.container(horizontal=True, gap="small", key="workspace_toolbar"):
        st.text_input("Название или ИНН", placeholder="Название компании или ИНН", key="rec_quick_search",
                      max_chars=200, label_visibility="collapsed", icon=":material/search:",
                      on_change=_set_quick_filter, args=("search",))
        for key in ("region", "industry"):
            _filter_select(options, label, key, active.get(key), quick=True,
                           on_change=partial(_set_quick_filter, key))
        if st.button("Все фильтры", icon=":material/tune:", key="rec_open_filters"):
            _filter_dialog(options, label, featured)
        sort = st.selectbox("Сортировка", list(SORT), format_func=SORT.__getitem__, key="rec_sort",
                            label_visibility="collapsed")
        compact = view_mode("rec_view_mode") == "Компактный список"
    if active:
        labels = {key: title for key, (_, title) in FILTER_SELECTS.items()}
        labels.update(search="Поиск", date_from="С даты", date_to="По дату", min_score="Приоритет от",
                      min_confidence="Достоверность от", min_amount="Сумма от", max_amount="Сумма до",
                      has_risk="Риск-события", identification="Идентификация", work_status="Статус работы")
        descriptions = {}
        for key, value in active.items():
            option = FILTER_SELECTS.get(key)
            options_map = options.get(option[0]) if option else None
            if isinstance(options_map, dict):
                value = options_map.get(value, value)
            elif key.startswith("date_"):
                value = format_date(value)
            elif key == "industry":
                value = industry_label(value)
            elif key == "event_type":
                value = label(value)
            elif key == "has_risk":
                value = "Есть" if value else "Нет в данных ленты"
            elif key == "identification":
                value = {"matched": "Сверено по ИНН", "unconfirmed": "Не подтверждено"}.get(value, value)
            elif key == "work_status":
                value = {"working": "В работе", "available": "Доступно"}.get(value, value)
            descriptions[key] = value
        st.html('<ul class="workspace-active-filters" aria-label="Применённые условия">'
                + "".join(f"<li>{labels.get(key, key)} · {escape(str(value))}</li>"
                          for key, value in descriptions.items()) + "</ul>")
        st.button("Сбросить фильтры", type="tertiary", key="rec_clear_filters", on_click=_clear_filters)
    return {**active}, sort, compact

def _risk_status(item):
    if item.get("hold"):
        return "Выявлен существенный риск · автоматическое предложение приостановлено"
    if item.get("has_risk"):
        return "Выявлено риск-событие · требуется проверка"
    return "Недостаточно данных для полной оценки рисков"


def _applicable_products(triggers, active_products, active_rules):
    products = {}
    for trigger in triggers:
        if trigger["type"] != "product":
            continue
        rule_ids = [trigger["rule_id"], *trigger.get("matched_rule_ids", [])]
        if active_rules is not None and not any(rule_id in active_rules for rule_id in rule_ids):
            continue
        for product in (trigger, *trigger.get("additional", [])):
            if product.get("product") and product.get("product_id") in active_products:
                products.setdefault(product["product_id"], product)
    return list(products.values())


def _format_rubles(amount):
    number = f"{amount:,.2f}".removesuffix(".00")
    return number.replace(",", "\u00a0").replace(".", ",") + "\u00a0₽"


def _score(item):
    st.markdown("#### Из чего складывается приоритет")
    if item.get("score") is None:
        st.caption("Приоритет для этой возможности не рассчитан.")
        return
    st.text(f"Коммерческий приоритет · {item['score']:g} из 100")
    for factor, name in FACTORS.items():
        data = (item.get("factors") or {}).get(factor)
        if data and data.get("value") is not None:
            weight = data.get("effective_weight") or data["weight"]
            st.progress(min(max(float(data["value"]) / 100, 0), 1),
                        text=f"{name} · {data['value']:g} / 100 · вес {weight:g}%")
            if data.get("basis"):
                st.caption(data["basis"])
        elif data:
            st.caption(f"{name} · нет данных")
    if item.get("featured_bonus"):
        st.caption(f"Базовый приоритет {item['base_score']:g} · актуальный триггер +{item['featured_bonus']}")
        if item.get("featured_reason"):
            st.caption(item["featured_reason"])
    st.caption("Баллы определяют порядок в ленте. Условия кредита и интерес клиента оцениваются отдельно.")


def _tracked_source(event_id, doc, key):
    tracked_link(data={"url": doc["url"]}, key=f"{key}_tracked",
                 on_clicked_change=partial(_set_action, event_id, "source", quiet=True))


def _render_event(row, key, label, *, hold):
    summary = row["summary"]
    st.subheader(label(summary["event_type"]))
    st.text(summary["description"])
    st.caption(f"Дата события · {format_date(row.get('event_date'))} · Обнаружено · {format_date(row.get('detected_at'))}")
    st.caption(STAGES.get(summary.get("status"), "Требует проверки"))
    if row.get("amount") is not None:
        st.text(f"Сумма контракта · {_format_rubles(row['amount'])}")
    if row.get("deadline"):
        st.text(f"Срок · {format_date(row['deadline'])}")
    for field, name in (("contract_status", "Статус контракта"), ("advance_rub", "Аванс, ₽"),
                        ("security_amount_rub", "Обеспечение, ₽"), ("store_address", "Адрес торговой точки")):
        if (value := summary.get("attributes", {}).get(field)) is not None:
            st.text(f"{name} · {value}")
    show_evidence(row["evidence"], key, link_clicked=partial(_tracked_source, row["event_id"]) if _token() else None)
    if not row["evidence"]:
        for index, source in enumerate(summary.get("sources", [])):
            source_link(source.get("name"), source.get("url"), f"{key}_unverified_{index}")
    triggers = summary.get("triggers", [])
    if not triggers:
        st.caption("Банковские рекомендации отсутствуют.")
    for trigger in triggers:
        for situation in trigger.get("situations") or [trigger.get("situation")]:
            if situation:
                st.text(situation)
        if trigger.get("category"):
            st.caption(trigger["category"])
        if trigger.get("type") == "risk":
            st.warning(trigger["reason"])

    products = (_applicable_products(triggers, row.get("active_products", []), row.get("active_rules"))
                if row["evidence"] and row.get("eligible") and not hold else [])
    if products:
        st.markdown("**Банковские продукты и применимость**")
        for product in products:
            st.text(product["product"])
            st.text(product.get("reason", ""))
            for check in product.get("checks", []):
                st.caption(check)
            if product.get("limitation"):
                st.caption(product["limitation"])
    elif summary.get("has_products") and not row.get("risk"):
        st.caption("По этому событию сейчас нет активной рекомендации.")


def _actions(item):
    if not _token():
        return
    event_id = item["id"]
    key = f"rec_action_{event_id}"
    with st.container(horizontal=True, gap="small"):
        states = (("favorite", "В избранное", "Убрать из избранного"),
                  ("working", "Взять в работу", "Завершить работу"))
        for action, add, remove in states:
            if st.button(remove if item.get(action) else add, key=f"{key}_{action}"):
                if _set_action(event_id, action, active=not item.get(action)):
                    _reset_pages()
                    st.rerun()
        if st.button("Релевантна", key=f"{key}_yes", disabled=item.get("relevant", False)):
            if _set_action(event_id, "relevant"):
                _reset_pages()
                st.rerun()
        with st.popover("Нерелевантна"):
            reason = st.selectbox("Причина", [None, *REASONS], key=f"{key}_reason",
                                  format_func=lambda value: REASONS.get(value, "Не указывать"))
            if st.button("Подтвердить оценку", key=f"{key}_no"):
                if _set_action(event_id, "irrelevant", reason=reason):
                    _reset_pages()
                    st.rerun()
        if st.button("Скрыть", key=f"{key}_hide"):
            if _set_action(event_id, "hidden"):
                _reset_pages()
                st.rerun()
    if item.get("irrelevant"):
        st.caption("Отмечена нерелевантной.")


def _company_detail(item, key, label):
    event_id, inn = item["id"], item["company_id"]
    seen_key = f"rec_opened_{event_id}"
    # Score the opening after rendering. The response used for this page keeps its current order.
    if _token() and not st.session_state.get(seen_key):
        st.session_state[seen_key] = _set_action(event_id, "opened", quiet=True)
    offset = st.session_state.get(f"{key}_offset", 0)
    try:
        detail = _call(f"/api/recommendations/{event_id}", params={"offset": offset})
    except DataUnavailable as exc:
        st.error(str(exc))
        return

    st.markdown("#### Информация о компании")
    company_facts(detail.get("company") or {}, inn)
    st.caption("ИНН сверён с реестром МСП" if item["matched"] else "Идентификация требует проверки")
    st.markdown("#### Почему рекомендована эта компания")
    st.text(item["summary"]["description"])
    if item.get("eligible"):
        st.caption("Подтверждённое событие указывает на потенциальную потребность. Факты и условия по каждому продукту приведены ниже.")
    else:
        st.caption("Перед коммерческим предложением нужно проверить применимость события и статус риска.")
    st.caption(_risk_status(detail))
    _score(item)
    if st.button("Объяснить с ИИ", key=f"{key}_ai", icon=":material/auto_awesome:"):
        agent_dialog({"company_id": inn, "inn": inn, "company_name": item["company_name"],
                      "recommendation_id": event_id, "event_id": event_id, "events": detail["events"],
                      "score": item.get("score"), "factors": item.get("factors"),
                      "has_risk": detail["has_risk"], "hold": detail["hold"]})
    st.markdown("#### Бизнес-события и доказательства")
    for row in detail["events"]:
        with st.container(border=True):
            _render_event(row, f"{key}_{row['event_id']}", label, hold=detail["hold"])
    if offset and st.button("Первое событие", key=f"{key}_first"):
        st.session_state[f"{key}_offset"] = 0
        st.rerun()
    if detail.get("next_offset") is not None and st.button("Ещё события", key=f"{key}_more"):
        st.session_state[f"{key}_offset"] = detail["next_offset"]
        st.rerun()


def _card(item, label, compact=False):
    event, inn = item["summary"], item["company_id"]
    key = f"rec_company_{inn}"
    triggers = event.get("triggers", [])
    title = next((trigger["situation"] for trigger in triggers if trigger.get("situation")
                  and item.get("selected_trigger") in [trigger["rule_id"], *trigger.get("matched_rule_ids", [])]), None)
    title = title or next((t["situation"] for t in triggers if t.get("situation")), label(event["event_type"]))
    with st.container(border=True, key=f"{key}_shell"):
        offer = None
        if item.get("eligible") and not item.get("hold") and event.get("has_evidence"):
            products = _applicable_products(triggers, item.get("active_products", []), item.get("active_rules"))
            offer = " · ".join(dict.fromkeys(product["product"] for product in products))
        status = ["Дата " + format_date(item.get("event_date")), _risk_status(item),
                  "ИНН сверён" if item["matched"] else "Идентификация требует проверки"]
        trigger_count = len(item.get("active_rules", []) if item.get("eligible") else event.get("rule_ids", []))
        if trigger_count > 1:
            status.append(f"Дополнительные триггеры · {trigger_count - 1}")
        workspace_summary(
            item["company_name"], meta=(industry_label(item.get("okved")), item.get("region"), f"ИНН {inn}",
                                        item.get("category")),
            event=title, description=event["description"], product=offer, product_label="Банковская возможность",
            status=status, score=item.get("score"), compact=compact,
        )
        panel = expandable_card(f"{item['company_name']} · {title}", key)
        if panel.open:
            with panel:
                _company_detail(item, key, label)
        _actions(item)


def show_recommendations(label, pipeline_status, registry_search):
    try:
        options = _call("/api/recommendations/filters")
    except DataUnavailable as exc:
        options = {}
        options_error = str(exc)
    else:
        options_error = None
    with st.container(key="studio_page_head"):
        title, tools = st.columns([2, 1], vertical_alignment="center")
        with title:
            st.title("Рекомендации для вас")
            st.caption("Компании с наиболее релевантными событиями и банковскими возможностями.")
        with tools:
            workspace_actions(label, options, open_assistant=st.query_params.get("assistant") == "1")
    if options_error:
        st.warning(options_error)
    st.caption("Подборка учитывает настройки и действия менеджера." if _token()
               else "Общая подборка. Войдите, чтобы сохранить действия и настроить рекомендации.")
    try:
        featured = _call("/api/triggers/featured")
    except ManagerAccessRequired as exc:
        _logout()
        st.error(str(exc))
        return
    except DataUnavailable as exc:
        featured = []
        st.warning(str(exc))
    show_featured(featured)
    with st.container(key="rec_feed", border=True):
        selected = st.session_state.get("rec_trigger")
        if selected:
            st.subheader(options.get("triggers", {}).get(selected, selected))
            st.button("Вернуться к рекомендациям", key="rec_clear_featured", on_click=_pick_featured, args=(None,))
        view = st.pills("Раздел ленты", list(VIEWS), default="recommended", required=True, wrap=False,
                        label_visibility="collapsed", format_func=VIEWS.__getitem__, key="rec_view", disabled=bool(selected))
        with st.container(horizontal=True, gap="small", key="v5_workspace_links"):
            for name, destination, key in (
                ("Все события", "feed", "rec_chronological"), ("Компании", "companies", "rec_companies"),
                ("Каталог триггеров", "triggers", "rec_catalog"),
            ):
                if st.button(name, key=key, type="tertiary"):
                    st.query_params["page"] = destination
                    st.query_params.pop("assistant", None)
                    st.rerun()
        if view in ("favorite", "working", "new") and not _token():
            st.info("Войдите, чтобы работать с этим разделом.")
            return
        if view == "review":
            if st.button("Открыть диагностику событий", key="rec_diagnostics"):
                st.session_state["studio_status_value"] = "review"
                st.session_state.pop("studio_status", None)
                st.query_params["page"] = "feed"
                st.rerun()
            with st.popover("Реестр МСП"):
                registry_search()
        params, sort, compact = _toolbar(options, label, selected)
        params.update(view=view, sort=sort, limit=20)
        if selected:
            params["trigger_id"] = selected
        signature = tuple(sorted(params.items()))
        if st.session_state.get("rec_signature") != signature:
            st.session_state["rec_signature"] = signature
            st.session_state["rec_cursors"] = [None]
        cursors = st.session_state.setdefault("rec_cursors", [None])
        if cursors[-1]:
            params["cursor"] = cursors[-1]
        try:
            page = _call("/api/recommendations", params=params)
        except RecommendationPageChanged as exc:
            _reset_pages()
            st.session_state["rec_page_notice"] = str(exc)
            st.rerun()
        except ManagerAccessRequired as exc:
            _logout()
            st.error(str(exc))
            return
        except DataUnavailable as exc:
            st.error(str(exc))
            return
        if notice := st.session_state.pop("rec_page_notice", None):
            st.info(notice)
        if not page["items"]:
            if page.get("updating"):
                st.info("Подборка обновляется из обработанных событий.")
            elif view == "new" and not page.get("previous_login_at"):
                st.info("Список новых событий появится после следующего входа.")
            elif st.session_state.get("rec_filters"):
                st.info("По этим фильтрам компаний нет. Измените условия или сбросьте фильтры.")
            else:
                st.info("Подходящих компаний нет.")
            pipeline_status()
        else:
            st.caption(f"Найдено компаний · {page['total']}")
            ids = [row["id"] for row in page["items"]]
            impressions = st.session_state.setdefault("rec_impressions", set())
            unseen = [key for key in ids if key not in impressions]
            if _token() and unseen:
                try:
                    _call("/api/recommendations/impressions", method="POST", payload={"ids": unseen})
                except DataUnavailable:
                    pass
                else:
                    impressions.update(unseen)
            for item in page["items"]:
                bonus = next((trigger["reason"] for trigger in featured
                              if trigger["trigger_id"] == item.get("featured_rule")), None)
                _card({**item, "selected_trigger": selected, "featured_reason": bonus}, label, compact)
        left, right = st.columns(2)
        if left.button("Предыдущие", key="rec_prev", disabled=len(cursors) == 1):
            cursors.pop()
            st.rerun()
        if right.button("Следующие 20", key="rec_next", disabled=not page["next_cursor"]):
            cursors.append(page["next_cursor"])
            st.rerun()
