"""Read-only views for the FactScope assistant."""
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import TypeAdapter, ValidationError

from backend.api.admin_reviews import require_operational_admin
from backend.api.recommendations import optional_manager
from backend.assistant_llm import IntentModel
from backend.card_assistant import (
    HELP, INN_IN_QUESTION, citations_for, citations_for_events, event_card, explain, intent,
    projected_card, reason_lines, score_lines,
)
from backend.database.events import list_candidates
from backend.models.recommendation import RecommendationFilters
from backend.repositories import recommendations
from backend.repositories.selection import select_events
from ml.card_assistant import select_summary
from shared.card_assistant import AssistantRequest, Explanation
from shared.contracts import EvidenceItem

router = APIRouter(prefix="/api/assistant", tags=["assistant"])
intent_model = IntentModel()
EVIDENCE = TypeAdapter(EvidenceItem)
REVIEW_STATUS = {"winner_conflict": "Обнаружено противоречие между документами",
                 "no_matching_rule": "Продуктовое правило не сработало"}
OVERVIEW_TITLES = {
    "overview": "Компании с верхних позиций текущей подборки",
    "reason": "С чего начать в текущей подборке",
    "summary": "События в верхней части текущей подборки",
    "score": "Приоритет компаний в текущей подборке",
    "evidence": "Подтверждения по верхним позициям текущей подборки",
}


def candidate_card(request):
    rows = list_candidates(reference=request.reference, document_id=request.document_id, source_name=request.source_name)
    if len(rows) != 1 or rows[0]["outcome"] in {"stale", "already_processed"}:
        raise HTTPException(404, "Результат проверки карточки отсутствует или устарел")
    row = rows[0]
    candidate = row["candidate"]
    outcome = row["outcome"]
    if candidate["status"] == "cancelled":
        status = "Отменено"
    elif outcome in REVIEW_STATUS:
        status = REVIEW_STATUS[outcome]
    elif candidate["status"] == "unverified":
        status = "Требует проверки"
    else:
        raise HTTPException(404, "Для объяснения сигнала откройте опубликованную карточку")

    source = row["source"]
    fragments = candidate.get("evidence_items") or []
    if not fragments and candidate.get("evidence"):
        fragments = [{"quote": candidate["evidence"], "source_url": source["url"]}]
    verified = []
    for fragment in fragments:
        try:
            item = EVIDENCE.validate_python(fragment)
        except ValidationError:
            continue
        if str(item.source_url) == source["url"] and item.matches(item.source_url, row.get("document_text") or ""):
            verified.append({**item.model_dump(mode="json"), "name": source["name"]})
    return {**candidate, "status": status, "diagnostic": True, "evidence": verified, "triggers": []}


def explain_overview(focus, manager, question):
    if focus == "navigation":
        return Explanation(mode="navigation", answer=HELP)
    if focus == "risk":
        return Explanation(mode="navigation", answer=(
            "Откройте раздел «Риск-события» в рекомендациях или задайте вопрос из карточки компании. "
            "Помощник покажет сохранённые сведения и документы по выбранной компании."
        ))
    topic = question.casefold()
    if focus not in OVERVIEW_TITLES or (focus == "reason" and not any(
        word in topic for word in ("компани", "рекоменд", "в работу", "продукт", "сигнал",
                                   "правил", "сработа", "выборк", "подборк")
    )):
        return Explanation(mode="insufficient", answer=(
            "Задайте вопрос о подборке или откройте карточку нужной компании. "
            "Например, спросите «Кого взять в работу и почему?»"
        ))

    page = recommendations.list_recommendations(RecommendationFilters(limit=3), manager)
    if not page["items"]:
        message = ("Подборка обновляется. Повторите запрос после обработки событий." if page["updating"]
                   else "В текущей подборке нет подходящих компаний.")
        return Explanation(mode="insufficient", answer=message)
    lines = [OVERVIEW_TITLES[focus]]
    evidence_groups = []
    for row in page["items"]:
        heading = f"{row['company_name'][:220]} · ИНН {row['company_id']}"
        if row.get("score") is not None:
            heading += f" · приоритет {row['score']:g} из 100"
        detail = recommendations.recommendation_detail(row["id"], limit=1) if row.get("id") else None
        event = next((item for item in (detail or {}).get("events", []) if item["event_id"] == row["id"]), None)
        if not event:
            lines.append(heading)
            continue
        card = projected_card(detail, event)
        citations = citations_for(card["evidence"])
        evidence_groups.append(citations)
        details = [heading]
        if description := card.get("description"):
            details.append(description[:320])
        if focus in ("reason", "overview"):
            details.extend(line[:320] for line in reason_lines(card)[:2])
        elif focus == "score":
            details.extend(score_lines(row)[1:4])
        elif focus == "evidence" and not citations:
            details.append("Подтверждающий фрагмент для этой позиции не сохранён.")
        lines.append("\n".join(details))
    return Explanation(mode="card", answer="\n\n".join(lines)[:4000], citations=citations_for_events(evidence_groups))


@router.post("/explain", response_model=Explanation)
def explain_card(request: AssistantRequest, response: Response, manager=Depends(optional_manager),
                 http_request: Request = None):
    if request.kind == "candidate" and http_request is not None:
        require_operational_admin(http_request, response, manager)
    response.headers["Cache-Control"] = "private, no-store" if manager else "no-store"
    fallback = intent(request.question)
    if request.kind == "overview" and fallback == "unknown" and "кого взять в работу" in request.question.casefold():
        fallback = "overview"
    # Anonymous public visitors can use deterministic explanations, but not the paid gateway.
    allow_model = not (http_request is not None and http_request.app.state.mode == "production" and manager is None)
    if not allow_model:
        focus, model_used = fallback, False
    else:
        focus, model_used = intent_model.resolve(request.question, request.kind, fallback)
    answer = explain_request(request, manager, focus, model_used, allow_model=allow_model)
    if model_used:
        return answer.model_copy(update={"model_used": True})
    return answer


def explain_request(request, manager, focus, model_used, *, allow_model=True):
    if request.kind == "overview":
        if INN_IN_QUESTION.search(request.question):
            return Explanation(mode="insufficient", answer="Откройте карточку компании, о которой задан вопрос.")
        return explain_overview(focus, manager, request.question)
    if request.kind == "candidate":
        return explain(candidate_card(request), request.question, focus=focus)

    detail = None
    if request.kind == "recommendation" or focus in {"risk", "score", "reason", "evidence"}:
        detail = recommendations.recommendation_detail(request.reference, limit=8)
    event = next((row for row in (detail or {}).get("events", []) if row["event_id"] == request.reference), None)
    if request.kind == "recommendation":
        if not detail or not event:
            raise HTTPException(404, "Рекомендация больше недоступна. Обновите ленту.")
        card = projected_card(detail, event)
        if focus == "summary":
            card["related_events"] = [
                projected_card(detail, row)
                for row in detail["events"] if row["event_id"] != request.reference and not row["needs_review"]
                and row["summary"].get("description")
            ][:3]
    else:
        rows = select_events(event_id=request.reference)
        if not rows:
            raise HTTPException(404, "Событие отсутствует в ленте")
        card = event_card({**rows[0], "status": "Подтверждённое событие"})
        if event:
            card.update(projected_card(detail, event))
        elif focus == "reason":
            card["eligible"] = False

    score = recommendations.opportunity_score(request.reference, detail["inn"], manager) if detail and focus == "score" else None
    risks = [projected_card(detail, event) for event in detail["events"] if event["risk"]] if detail and focus == "risk" else []
    if not risks and focus == "risk" and any(trigger["type"] == "risk" for trigger in card.get("triggers", [])):
        risks = [card]
    answer = explain(card, request.question, focus=focus, score=score, risks=risks)
    # Send card data only for an active, unrestricted recommendation.
    if (allow_model and not model_used and focus in {"summary", "reason"} and not INN_IN_QUESTION.search(request.question)
            and not card.get("hold") and not card.get("has_risk") and not card.get("risk_review")
            and card.get("eligible") is True):
        return select_summary(answer, focus, model=intent_model)
    return answer
