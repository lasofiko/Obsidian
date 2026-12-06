"""Build answers from bounded, current read models without inferring new facts."""
from itertools import zip_longest
import re

from pydantic import ValidationError

from shared.card_assistant import Citation, Explanation

HELP = ("В «Рекомендациях» можно открыть подборку, выбрать компанию и посмотреть, из чего складывается её приоритет. "
        "В «Ленте» доступны события, причины проверки и архив. Откройте карточку, чтобы задать вопрос по её данным.")
MISSING = "Для ответа в текущей карточке недостаточно сохранённых данных."
COUNTERS = {"product": "Релевантность продукта", "significance": "Значимость", "recency": "Актуальность",
            "evidence": "Достоверность", "preference": "Предпочтения", "potential": "Коммерческий потенциал",
            "independence": "Связанные возможности"}
INN_IN_QUESTION = re.compile(r"\b(?:[0-9]{10}|[0-9]{12})\b")


def intent(question):
    query = " ".join(question.casefold().replace("ё", "е").split())
    if any(fragment in query for fragment in ("где найти", "как открыть", "куда нажать", "как пользоваться")):
        return "navigation"
    if any(fragment in query for fragment in ("перспективн", "топ компаний", "лучшие компании", "кого выбрать")):
        return "overview"
    if any(fragment in query for fragment in ("приоритет", "скоринг", "балл")):
        return "score"
    if any(fragment in query for fragment in ("риск", "задолжен", "банкрот", "ограничен")):
        return "risk"
    if any(fragment in query for fragment in ("доказател", "цитат", "источник", "подтвержда", "противореч")):
        return "evidence"
    if any(fragment in query for fragment in ("почему", "триггер", "продукт", "предложени", "обсудить", "рекоменд")):
        return "reason"
    if any(fragment in query for fragment in ("что произошло", "что случилось", "событи", "компани", "кратко")):
        return "summary"
    return "unknown"


def citations_for(fragments):
    result = []
    seen = set()
    for item in fragments:
        try:
            citation = Citation.model_validate(item)
        except ValidationError:
            continue
        if citation.source_url.username or citation.source_url.password:
            continue
        key = (str(citation.source_url), citation.quote)
        if key not in seen:
            result.append(citation)
            seen.add(key)
        if len(result) == 5:
            break
    return result


def citations_for_events(evidence_groups):
    """Reserve places for different events before adding extra fragments."""
    groups = (citations_for(evidence) for evidence in evidence_groups)
    return citations_for(citation for batch in zip_longest(*groups) for citation in batch if citation)


def event_card(row):
    documents = row.get("evidence") or []
    sources = {source.get("url"): source.get("name") for source in row.get("sources", [])}
    evidence = [{**item, "name": sources.get(item.get("source_url"))} for item in documents]
    return {**row, "evidence": evidence}


def projected_card(detail, event):
    fragments = [{"quote": fragment["quote"], "source_url": source["url"], "name": source.get("source_name")}
                 for source in event["evidence"] for fragment in source.get("fragments", [])]
    company = detail.get("company") or {}
    return {**event["summary"], "status": "Подтверждённое событие" if not event["needs_review"] else "Требует проверки",
            "company_name": company.get("full_name") or company.get("name"), "inn": detail["inn"],
            "event_date": event["event_date"], "evidence": fragments,
            "hold": detail["hold"], "has_risk": detail["has_risk"], "eligible": event["eligible"],
            "active_products": event["active_products"], "active_rules": event["active_rules"]}


def reason_lines(card):
    if card.get("hold"):
        return ["Автоматическое предложение приостановлено из-за сохранённого риск-события. Проверьте раздел рисков."]
    if not card.get("evidence"):
        return ["В карточке нет сохранённого подтверждения для объяснения банковского предложения."]
    if card.get("eligible") is False:
        return ["Эта возможность не входит в активную коммерческую подборку. Проверьте статус события и риски по карточке."]
    lines = []
    for trigger in card.get("triggers", []):
        if trigger.get("type") == "risk":
            continue
        active_rules = card.get("active_rules")
        primary_active = active_rules is None or trigger.get("rule_id") in active_rules
        matched_active = active_rules is not None and bool(set(trigger.get("matched_rule_ids", [])) & set(active_rules))
        if not primary_active and not matched_active:
            continue
        for product in (trigger, *trigger.get("additional", [])):
            if not product.get("product") or not product.get("reason"):
                continue
            if "active_products" in card and product.get("product_id") not in card["active_products"]:
                continue
            if not primary_active:
                lines.append(f"{product['product']} · Есть действующее правило, но отдельное обоснование для него не сохранено.")
                if len(lines) >= 8:
                    return lines[:8]
                continue
            blocked = ("Приостановлено" if product.get("blocked") or card.get("hold") else "Предмет для обсуждения")
            proposal = f"{blocked} · {product['product']}. {product['reason']}"
            checks = [f"Уточнить · {check}" for check in product.get("checks", [])[:2]]
            # Keep each proposal and its conditions in one selectable excerpt.
            lines.append("\n".join([proposal, *checks]))
            if len(lines) >= 8:
                return lines[:8]
    return lines


def score_lines(score):
    if not score or score.get("score") is None:
        return ["Для этой карточки нет актуального коммерческого приоритета."]
    result = [f"Приоритет в текущей подборке · {score['score']:g} из 100"]
    for field, name in COUNTERS.items():
        factor = (score.get("factors") or {}).get(field)
        if factor and factor.get("value") is not None:
            result.append(f"{name} · {factor['value']:g} из 100")
    if score.get("featured_bonus"):
        result.append(f"Бонус актуального триггера · +{score['featured_bonus']}")
    return result


def explain(card, question, *, focus=None, score=None, risks=()):
    if any(value != card.get("inn") for value in INN_IN_QUESTION.findall(question)):
        return Explanation(mode="insufficient", answer="Откройте карточку компании, о которой задан вопрос.")
    action = focus or intent(question)
    if action == "navigation":
        return Explanation(mode="navigation", answer=HELP)
    if action in ("unknown", "overview"):
        return Explanation(mode="insufficient", answer="В этой карточке доступны объяснения события, продуктов, приоритета, рисков и источников.")

    evidence = card.get("evidence", [])
    related = []
    status = card.get("status")
    lines = [status] if status else []
    if card.get("reason"):
        lines.append(card["reason"])
    if card.get("diagnostic"):
        if card.get("description"):
            lines.append(card["description"])
        if not evidence:
            lines.append("Сохранённого подтверждающего фрагмента нет.")
    elif action == "score":
        lines.extend(score_lines(score))
    elif action == "risk":
        if card.get("hold"):
            lines.append("Автоматическое предложение приостановлено из-за сохранённого риск-события.")
        if risks:
            evidence = [item for risk in risks for item in risk.get("evidence", [])]
            for risk in risks:
                lines.extend(item["reason"] for item in risk.get("triggers", []) if item.get("type") == "risk")
        else:
            labels = card.get("risk_review") or []
            lines.extend(labels)
            if not labels:
                lines.append("В этом ответе нет сохранённых оснований для полной оценки рисков.")
            evidence = []
    elif action == "evidence":
        lines.append("В карточке сохранены следующие фрагменты." if evidence else "Сохранённого подтверждающего фрагмента нет.")
    elif action == "reason":
        lines.extend(reason_lines(card))
    else:
        related = card.get("related_events", [])
        if card.get("description"):
            lines.append(card["description"][:1200] if related else card["description"])
        if card.get("event_date"):
            lines.append(f"Дата события · {card['event_date']}")
        lines.extend(f"Связанное событие · {event['description'][:320]}" for event in related)
    text = "\n\n".join(dict.fromkeys(lines))[:4000].strip()
    citations = citations_for_events([evidence, *(event["evidence"] for event in related)])
    return Explanation(answer=text or MISSING, mode="card" if text else "insufficient", citations=citations)
