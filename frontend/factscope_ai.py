"""One dialog and an explicit adapter contract for FactScope AI."""
from collections.abc import Callable
from typing import TypedDict

import streamlit as st

from frontend.company_card import source_link

QUESTIONS = (
    "Почему мне рекомендована эта компания?", "Какие компании наиболее перспективны сегодня?",
    "Какие банковские продукты подходят этой компании?", "Какие риски необходимо учитывать?",
    "Объясни причины высокого приоритета.", "Какие события произошли у этой компании?",
    "Какие данные подтверждают рекомендацию?", "Помоги подготовить предложение для клиента.",
)


class AgentContext(TypedDict, total=False):
    company_id: str | None
    recommendation_id: str
    company_name: str
    inn: str | None
    event_id: str | None
    events: list[dict]
    score: float | None
    factors: dict | None
    has_risk: bool
    hold: bool


class AgentReply(TypedDict, total=False):
    text: str
    sources: list[dict]


AgentAdapter = Callable[[str, AgentContext, list[dict]], AgentReply | None]


def _reset():
    st.session_state["factscope_ai_messages"] = []
    st.session_state["factscope_ai_question"] = ""
    st.session_state["factscope_ai_suggestions"] = None
    st.session_state["factscope_ai_status"] = "input"


def _choose():
    if question := st.session_state.get("factscope_ai_suggestions"):
        st.session_state["factscope_ai_question"] = question


def _dismiss():
    st.query_params.pop("assistant", None)


@st.dialog("FactScope AI", width="large", on_dismiss=_dismiss)
def agent_dialog(context: AgentContext | None = None, adapter: AgentAdapter | None = None):
    context = context or {}
    identity = (context.get("company_id"), context.get("recommendation_id"), context.get("event_id"))
    if st.session_state.get("factscope_ai_identity") != identity:
        st.session_state["factscope_ai_identity"] = identity
        _reset()
    st.caption("Интеллектуальный помощник банковского менеджера")
    if context.get("company_name"):
        st.text(context["company_name"] + (f" · ИНН {context['inn']}" if context.get("inn") else ""))
    else:
        st.caption("Контекст · Подборка компаний")
    if adapter is None:
        st.info("ИИ-помощник подготовлен к подключению")
    left, right = st.columns(2)
    left.button("Новый диалог", key="factscope_ai_reset", on_click=_reset)
    if right.button("Закрыть", key="factscope_ai_close"):
        _dismiss()
        st.rerun()
    messages = st.session_state.get("factscope_ai_messages", [])
    for msg in messages:
        with st.chat_message(msg["role"]):
            st.text(msg["text"])
            for index, item in enumerate(msg.get("sources", [])):
                source_link(item.get("name"), item.get("url"), f"assistant_source_{msg['id']}_{index}")
    st.selectbox("Быстрые вопросы", QUESTIONS, index=None, key="factscope_ai_suggestions",
                 on_change=_choose, placeholder="Выберите вопрос")
    question = st.text_input("Сообщение", key="factscope_ai_question", max_chars=2000)
    if st.button("Отправить", key="factscope_ai_send", disabled=adapter is None or not question.strip()) and adapter:
        st.session_state["factscope_ai_status"] = "sending"
        with st.spinner("Ожидаем ответ…"):
            try:
                reply = adapter(question.strip(), context, messages.copy())
            except Exception:
                st.session_state["factscope_ai_status"] = "error"
            else:
                messages.append({"role": "user", "text": question.strip(), "id": len(messages)})
                if reply and reply.get("text"):
                    messages.append({**reply, "role": "assistant", "id": len(messages)})
                    st.session_state["factscope_ai_status"] = "success"
                else:
                    st.session_state["factscope_ai_status"] = "empty"
                st.session_state["factscope_ai_messages"] = messages
        st.rerun(scope="fragment")
    if st.session_state.get("factscope_ai_status") == "error":
        st.error("Ответ получить не удалось. Повторите запрос.")
    if st.session_state.get("factscope_ai_status") == "empty":
        st.warning("Помощник не вернул ответ.")
    with st.expander("Источники и доказательства"):
        items = [doc for event in context.get("events", []) for doc in event.get("evidence", []) if doc.get("url")]
        if not items:
            st.caption("В текущем контексте ссылки отсутствуют.")
        for index, item in enumerate(items):
            source_link(item.get("source_name"), item.get("url"), f"assistant_context_{index}")


def agent_panel():
    with st.container(border=True, key="factscope_ai_panel"):
        description, button = st.columns([4, 1], vertical_alignment="center")
        with description:
            st.subheader("FactScope AI")
            st.caption("Интеллектуальный помощник банковского менеджера")
        with button:
            if st.button("Открыть помощника", icon=":material/auto_awesome:", key="recommendations_ai"):
                agent_dialog()
