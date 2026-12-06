"""Conversational workspace for explanations backed by FactScope's records."""
from typing import TypedDict

import streamlit as st

from frontend.assistant_data import make_data_reply, render_data_artifact
from frontend.company_card import safe_source, source_link
from frontend.data_provider import DataUnavailable, load_card_explanation

HISTORY_LIMIT = 12
CONVERSATION_LIMIT = 12
CONVERSATIONS = "factscope_ai_conversations"
COMPOSER = "factscope_ai_composer"
PENDING = "factscope_ai_pending"
CUSTOM_COMPOSER = "factscope_ai_custom_composer"


class AgentContext(TypedDict, total=False):
    company_id: str | None
    recommendation_id: str
    company_name: str
    inn: str | None
    event_id: str | None
    candidate_reference: str | None
    document_id: str | None
    source_name: str | None
    region: str | None
    okved: str | None
    events: list[dict]
    score: float | None
    factors: dict | None
    has_risk: bool
    hold: bool


def _reset(identity):
    st.session_state[CONVERSATIONS].pop(identity, None)
    st.session_state.pop(PENDING, None)
    st.session_state.pop(CUSTOM_COMPOSER, None)


def _queue(identity, question):
    st.session_state[PENDING] = identity, question.strip()


def _choose_suggestion(identity, question):
    st.session_state.pop(CUSTOM_COMPOSER, None)
    _queue(identity, question)


def _show_composer(identity):
    st.session_state[CUSTOM_COMPOSER] = identity


def _compose(identity):
    if question := st.session_state.get(COMPOSER):
        _queue(identity, question)


def _dismiss():
    st.session_state.pop(CUSTOM_COMPOSER, None)
    st.session_state.pop("factscope_ai_open", None)
    st.query_params.pop("assistant", None)


def _target(context):
    if reference := context.get("recommendation_id"):
        return {"kind": "recommendation", "reference": reference}
    if reference := context.get("event_id"):
        return {"kind": "event", "reference": reference}
    if reference := context.get("candidate_reference"):
        if context.get("document_id") and context.get("source_name"):
            return {"kind": "candidate", "reference": reference, "document_id": context["document_id"],
                    "source_name": context["source_name"]}
        return None
    return None if context.get("company_name") else {"kind": "overview"}


def _show_sources(message):
    sources = {}
    quotes = {}
    for item in (*message.get("citations", ()), *message.get("sources", ())):
        url = safe_source(item.get("source_url"))
        name = item.get("name")
        if not url and (not name or item.get("source_url")):
            continue
        sources.setdefault((url, name if not url else None), name or "Первоисточник")
        if url and (quote := item.get("quote")):
            quotes.setdefault((url, quote), name)

    if not sources:
        return
    with st.container(key=f"factscope_ai_sources_{message['id']}", gap="small"):
        st.caption("Источники")

        def display(entries, start=0):
            with st.container(horizontal=True, gap="small", vertical_alignment="center"):
                for position, ((url, _), name) in enumerate(entries, start):
                    if url:
                        source_link(name, url, key=f"assistant_source_{message['id']}_{position}")
                    else:
                        st.text(name)

        entries = list(sources.items())
        display(entries[:3])
        if len(entries) > 3:
            with st.expander(f"Ещё источники · {len(entries) - 3}"):
                display(entries[3:], start=3)
        if quotes:
            with st.expander(f"Цитаты из источников · {len(quotes)}", expanded=message.get("show_quotes", False)):
                for (_, quote), name in quotes.items():
                    if name:
                        st.caption(name)
                    st.text(quote)


def _message(message):
    with st.chat_message(message["role"]):
        if message.get("error"):
            st.warning(message["text"])
            return
        if message["role"] == "assistant":
            st.caption("Вопрос распознан ИИ · ответ по данным FactScope"
                       if message.get("model_used") and not message.get("model_summary") else
                       "Ответ по данным FactScope")
        st.text(message["text"])
        if message.get("model_summary"):
            st.caption("Главное из проверенного ответа · выделено ИИ")
            st.text(message["model_summary"])
        if artifact := message.get("artifact"):
            render_data_artifact(artifact, key=f"factscope_ai_artifact_{message['id']}")
        if message["role"] == "assistant":
            _show_sources(message)


def _answer(question, context, target, messages):
    token = st.session_state.get("rec_token")
    previous = next((msg["artifact"] for msg in reversed(messages) if msg.get("artifact")), None)
    if structured := make_data_reply(question, context, token=token, previous=previous):
        return structured
    reply = load_card_explanation(target, question, token=token)
    return {
        "text": reply.answer, "model_used": reply.model_used, "model_summary": reply.model_summary,
        "citations": [item.model_dump(mode="json") for item in reply.citations],
        "show_quotes": any(word in question.casefold() for word in ("цитат", "доказательств", "первоисточник")),
    }


def _suggestions(kind):
    if kind == "candidate":
        return (
            (":material/fact_check:", "Почему требуется проверка?", "Почему результат требует проверки?"),
            (":material/description:", "Показать доказательства", "Какие данные подтверждают событие?"),
        )
    if kind == "overview":
        return (
            (":material/flag:", "С кого начать", "Какие компании наиболее перспективны сегодня?"),
            (":material/table_chart:", "Таблица рекомендаций", "Покажи таблицу рекомендаций"),
            (":material/bar_chart:", "По типам событий", "Построй диаграмму рекомендаций по типам событий"),
        )
    return (
        (":material/description:", "Почему эта компания?", "Почему мне рекомендована эта компания?"),
        (":material/fact_check:", "Проверить риски", "Какие риски необходимо учитывать?"),
        (":material/table_chart:", "Таблица событий", "Покажи таблицу событий компании"),
        (":material/bar_chart:", "По типам событий", "Построй диаграмму событий по типам"),
    )


def _quick_questions(identity, kind):
    with st.container(horizontal=True, key="factscope_ai_prompts", gap="small"):
        for index, (icon, label, suggestion) in enumerate(_suggestions(kind)):
            st.button(label, icon=icon, key=f"factscope_ai_prompt_{index}",
                      on_click=_choose_suggestion, args=(identity, suggestion))
        st.button("Другое", icon=":material/edit:", key="factscope_ai_other",
                  on_click=_show_composer, args=(identity,))


def _context_source(context):
    for event in context.get("events", []):
        for document in event.get("evidence", []):
            if url := safe_source(document.get("url")):
                st.link_button("Источник карточки", url, key="factscope_ai_context_source",
                               icon=":material/open_in_new:", type="tertiary")
                return


@st.dialog("Помощник FactScope", width="large", on_dismiss=_dismiss)
def agent_dialog(context: AgentContext | None = None):
    st.session_state["factscope_ai_open"] = True
    context = context or {}
    target = _target(context)
    identity = (context.get("company_id"), tuple((target or {}).items()))
    conversations = st.session_state.setdefault(CONVERSATIONS, {})
    messages = conversations.get(identity, [])
    pending_identity, pending_question = st.session_state.pop(PENDING, (None, ""))
    question = pending_question if pending_identity == identity else ""
    with st.container(key="factscope_ai_chat", gap="small"):
        with st.container(key="factscope_ai_header", horizontal=True, vertical_alignment="center", gap="small"):
            scope = context.get("company_name") or "Текущая подборка компаний"
            if context.get("inn"):
                scope += f" · ИНН {context['inn']}"
            st.text(scope)
            st.button("Новый диалог", icon=":material/add:", key="factscope_ai_reset",
                      type="tertiary", disabled=not messages and not question, on_click=_reset, args=(identity,))
        with st.container(key="factscope_ai_thread", height=440, border=False, autoscroll=bool(messages or question)):
            for message in messages:
                _message(message)
            if question and target:
                index = messages[-1]["id"] + 1 if messages else 0
                prompt = {"role": "user", "text": question, "id": index}
                _message(prompt)
                with st.spinner("Проверяю данные FactScope…"):
                    try:
                        reply = _answer(question, context, target, messages)
                    except DataUnavailable as exc:
                        reply = {"text": str(exc), "error": True}
                answer = {**reply, "role": "assistant", "id": index + 1}
                _message(answer)
                conversations.pop(identity, None)
                conversations[identity] = (messages + [prompt, answer])[-HISTORY_LIMIT:]
                if len(conversations) > CONVERSATION_LIMIT:
                    conversations.pop(next(iter(conversations)))
            elif not messages:
                with st.container(key="factscope_ai_welcome"):
                    st.subheader("Что хотите узнать?")
                    if target is None:
                        st.caption("Для этой записи нет карточки с данными, доступными помощнику.")
                    else:
                        st.caption("Уточните причину рекомендации, проверьте источник или сравните данные.")
                        _quick_questions(identity, target["kind"])
                        _context_source(context)
        if target:
            if messages or question:
                _quick_questions(identity, target["kind"])
            if st.session_state.get(CUSTOM_COMPOSER) == identity:
                st.chat_input("Сообщение помощнику", key=COMPOSER, on_submit=_compose,
                              args=(identity,), max_chars=1000)
        st.caption("Используйте только открытые данные. Запрос может обработать языковая модель.")
