"""Read-only views for the FactScope assistant."""
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import TypeAdapter, ValidationError

from backend.api.recommendations import optional_manager
from backend.assistant_llm import IntentModel
from backend.card_assistant import HELP, INN_IN_QUESTION, event_card, explain, intent, projected_card
from backend.database.events import list_candidates
from backend.models.recommendation import RecommendationFilters
from backend.repositories import recommendations
from backend.repositories.selection import select_events
from ml.card_assistant import rephrase
from shared.card_assistant import AssistantRequest, Explanation
from shared.contracts import EvidenceItem

router = APIRouter(prefix="/api/assistant", tags=["assistant"])
intent_model = IntentModel()
EVIDENCE = TypeAdapter(EvidenceItem)
REVIEW_STATUS = {"winner_conflict": "Обнаружено противоречие между документами",
                 "no_matching_rule": "Продуктовое правило не сработало"}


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


def explain_overview(focus, manager):
    if focus != "overview":
        return Explanation(mode="navigation", answer=HELP)
    page = recommendations.list_recommendations(RecommendationFilters(limit=3), manager)
    if not page["items"]:
        message = ("Подборка обновляется. Повторите запрос после обработки событий." if page["updating"]
                   else "В текущей подборке нет подходящих компаний.")
        return Explanation(mode="insufficient", answer=message)
    lines = ["Компании с верхних позиций текущей подборки"]
    for row in page["items"]:
        lines.append(f"{row['company_name']} · ИНН {row['company_id']} · приоритет {row['score']:g} из 100")
    return Explanation(mode="card", answer="\n".join(lines))


@router.post("/explain", response_model=Explanation)
def explain_card(request: AssistantRequest, response: Response, manager=Depends(optional_manager)):
    response.headers["Cache-Control"] = "private, no-store" if manager else "no-store"
    focus, model_used = intent_model.resolve(request.question, request.kind, intent(request.question))
    answer = explain_request(request, manager, focus, model_used)
    if model_used:
        return answer.model_copy(update={"model_used": True})
    return answer


def explain_request(request, manager, focus, model_used):
    if request.kind == "overview":
        if INN_IN_QUESTION.search(request.question):
            return Explanation(mode="insufficient", answer="Откройте карточку компании, о которой задан вопрос.")
        return explain_overview(focus, manager)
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
            card["related_summaries"] = [
                f"Связанное событие · {row['summary']['description'][:320]}"
                for row in detail["events"] if row["event_id"] != request.reference and not row["needs_review"]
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
    # At most one LLM call per request. Never rephrase risk explanations or restricted cards.
    if (not model_used and focus in {"summary", "reason"} and not INN_IN_QUESTION.search(request.question)
            and not card.get("hold") and not card.get("has_risk") and not card.get("risk_review")
            and card.get("eligible") is not False):
        return rephrase(answer, focus, model=intent_model)
    return answer
