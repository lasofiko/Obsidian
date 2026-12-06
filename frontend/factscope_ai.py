"""One dialog for explanations backed by FactScope's saved records."""
from typing import TypedDict

import streamlit as st

from frontend.company_card import source_link
from frontend.data_provider import DataUnavailable, load_card_explanation

QUESTIONS = (
    "Почему мне рекомендована эта компания?", "Какие компании наиболее перспективны сегодня?",
    "Какие банковские продукты подходят этой компании?", "Какие риски необходимо учитывать?",
    "Объясни причины высокого приоритета.", "Какие события произошли у этой компании?",
    "Какие данные подтверждают рекомендацию?", "Помоги подготовить предложение для клиента.",
)
HISTORY_LIMIT = 12


class AgentContext(TypedDict, total=False):
    company_id: str | None
    recommendation_id: str
    company_name: str
    inn: str | None
    event_id: str | None
    candidate_reference: str | None
    document_id: str | None
    source_name: str | None
    events: list[dict]
    score: float | None
    factors: dict | None
    has_risk: bool
    hold: bool


def _reset():
    st.session_state["factscope_ai_messages"] = []
    st.session_state["factscope_ai_question"] = ""
    st.session_state["factscope_ai_suggestions"] = None


def _choose():
    if question := st.session_state.get("factscope_ai_suggestions"):
        st.session_state["factscope_ai_question"] = question


def _dismiss():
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


def _message(message):
    with st.chat_message(message["role"]):
        if message["role"] == "assistant":
            st.caption("Вопрос распознан ИИ · ответ по данным FactScope"
                       if message.get("model_used") and not message.get("model_summary") else
                       "Ответ по данным FactScope")
        st.text(message["text"])
        if message.get("model_summary"):
            st.caption("Пояснение ИИ · сверяйте с проверенными данными")
            st.text(message["model_summary"])
        for index, item in enumerate(message.get("citations", [])):
            st.text(item["quote"])
            source_link(item.get("name"), item["source_url"], f"assistant_source_{message['id']}_{index}")


@st.dialog("FactScope AI", width="large", on_dismiss=_dismiss)
def agent_dialog(context: AgentContext | None = None):
    context = context or {}
    target = _target(context)
    identity = (context.get("company_id"), tuple((target or {}).items()))
    if st.session_state.get("factscope_ai_identity") != identity:
        st.session_state["factscope_ai_identity"] = identity
        _reset()
    st.caption("Объясняет события и рекомендации по данным FactScope. Каждый вопрос обрабатывается отдельно.")
    st.caption("Не вводите конфиденциальные сведения: формулировка вопроса может обрабатываться языковой моделью.")
    if context.get("company_name"):
        st.text(context["company_name"] + (f" · ИНН {context['inn']}" if context.get("inn") else ""))
    else:
        st.caption("Контекст · Подборка компаний")
    if target is None:
        st.info("У этой записи пока нет карточки, которую может объяснить помощник.")

    left, right = st.columns(2)
    left.button("Новый диалог", key="factscope_ai_reset", on_click=_reset)
    if right.button("Закрыть", key="factscope_ai_close"):
        _dismiss()
        st.rerun()
    messages = st.session_state.get("factscope_ai_messages", [])
    for msg in messages:
        _message(msg)

    if target and target["kind"] == "candidate":
        questions = ("Почему результат требует проверки?", "Какие данные подтверждают событие?", "Что произошло?")
    elif context:
        questions = tuple(question for question in QUESTIONS if question != QUESTIONS[1])
    else:
        questions = (QUESTIONS[1], "Как пользоваться рекомендациями?")
    st.selectbox("Быстрые вопросы", questions, index=None, key="factscope_ai_suggestions",
                 on_change=_choose, placeholder="Выберите вопрос")
    question = st.text_input("Сообщение", key="factscope_ai_question", max_chars=1000)
    if st.button("Отправить", key="factscope_ai_send", disabled=target is None or not question.strip()):
        with st.spinner("Читаю данные карточки…"):
            try:
                reply = load_card_explanation(target, question.strip(), token=st.session_state.get("rec_token"))
            except DataUnavailable as exc:
                st.warning(str(exc))
            else:
                index = messages[-1]["id"] + 1 if messages else 0
                incoming = [
                    {"role": "user", "text": question.strip(), "id": index},
                    {"role": "assistant", "text": reply.answer, "id": index + 1,
                     "model_used": reply.model_used, "model_summary": reply.model_summary,
                     "citations": [item.model_dump(mode="json") for item in reply.citations]},
                ]
                st.session_state["factscope_ai_messages"] = (messages + incoming)[-HISTORY_LIMIT:]
                for message in incoming:
                    _message(message)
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
            st.caption("Помощник банковского менеджера")
        with button:
            if st.button("Открыть помощника", icon=":material/auto_awesome:", key="recommendations_ai"):
                agent_dialog()
