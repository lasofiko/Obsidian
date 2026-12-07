"""Project changed publications from the durable inbox without running ML."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
import logging
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter, ValidationError
from psycopg.types.json import Jsonb
from sqlalchemy import text

from backend.history_checks import historical_rejection
from backend.models.contracts import Candidate
from backend.models.event import Event
from backend.recommendation_policy import load_recommendation_policy
from backend.repositories.registry import engine
from backend.rules import triggers_for
from shared.contracts import EvidenceItem, RawRecord

EVIDENCE = TypeAdapter(EvidenceItem)
URL = TypeAdapter(HttpUrl)
SIGNIFICANCE = {"low": 45, "medium": 70, "high": 95}
APPLICABILITY = {"existing": 85, "evidence": 95, "normalized_input": 100}
CLOSED_CONTRACT = {"completed", "fulfilled", "terminated", "cancelled", "void", "closed", "executed"}
TENDER_TYPES = {"construction_tender_won", "tender_won", "large_contract_signed"}
CONFIGURED_CHECKS = {
    "tender_winner_credit": "Сверить текущий статус и срок исполнения контракта, сумму, аванс и потребность в финансировании.",
    "store_opening": "Уточнить адрес, дату открытия, наличие розничных продаж и способ приёма платежей.",
    "secured_tender_win": "Сверить сумму, срок, допустимость гарантии и факт предоставления обеспечения.",
}
logger = logging.getLogger(__name__)


class FinancialPeriod(BaseModel):
    model_config = ConfigDict(strict=True)

    unit: str
    year: int


class ProjectionAttributes(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)

    security_status: str | None = None
    contract_status: str | None = None
    stage: str | None = None
    company_role: str | None = None
    changes_pct: dict[str, int | float] = Field(default_factory=dict)
    financial_periods: list[FinancialPeriod] = Field(default_factory=list)


def parsed_date(value):
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def numeric(value):
    if type(value) not in (int, float, str, Decimal):
        return None
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        return None
    return number if number.is_finite() and 0 <= number < 10**18 else None


def proof_for(event, source):
    record = source["record"]
    candidate = source.get("candidate") or {}
    if (not isinstance(record, dict) or not isinstance(candidate, dict)
            or source.get("candidate_status") != "verified"
            or candidate.get("inn") != event["inn"]
            or candidate.get("event_type") != event["event_type"]):
        return None
    try:
        url = URL.validate_python(record["source_url"])
    except (ValidationError, KeyError):
        return None
    if not url.host or url.username or url.password:
        return None
    document_text = record.get("text") or ""
    primary = source.get("quote")
    if not isinstance(document_text, str) or not isinstance(primary, str) or not primary or primary not in document_text:
        return None
    fragments = []
    items = candidate.get("evidence_items") or []
    if not isinstance(items, list):
        return None
    if not items:
        items = [{"source_url": str(url), "quote": source["quote"]}]
    for item in items:
        try:
            proof = EVIDENCE.validate_python(item)
        except ValidationError:
            continue
        if proof.matches(url, document_text):
            fragments.append(proof.model_dump(mode="json"))
    if not any(item["quote"] == primary for item in fragments):
        return None
    try:
        archived = Candidate.model_validate({
            **candidate, "status": "verified", "event_key": source.get("event_key") or event["event_id"],
            "evidence": primary, "evidence_items": fragments,
        })
        original = RawRecord.model_validate(record)
    except ValidationError:
        return None
    if historical_rejection(archived, original):
        return None

    fields = {}
    attributes = event.get("attributes") or {}
    key = source.get("event_key") or ""
    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    if event["event_type"] == "construction_tender_won" and key.startswith("eis:"):
        parts = key.split(":", 2)
        if len(parts) == 3:
            fields.update(purchase_number=parts[1], lot=parts[2], winner_inn=event["inn"],
                          supplier_status="Победитель итогового протокола")
    if metadata.get("document_type") == "structured_signal" and attributes.get("financial_periods"):
        fields["financial_periods"] = attributes["financial_periods"]
    return {
        "document_id": source["document_id"], "event_id": event["event_id"], "company_id": event["inn"],
        "source_name": record.get("source"), "url": str(url), "title": record.get("title"),
        "source_type": metadata.get("document_type") or
                       ("tender_protocol" if fields.get("purchase_number") else None),
        "published_at": record.get("published_at"), "collected_at": record.get("collected_at"),
        "processed_at": source.get("processed_at"), "event_date": candidate.get("event_date"),
        "fragments": fragments, "structured": fields,
    }


def project_event(row, sources, policy, catalog):
    event = Event.model_validate(row["payload"]).model_dump(mode="json")
    attrs = event.get("attributes") or {}
    fields = ProjectionAttributes.model_validate(attrs)
    unique_documents = {}
    for item in sources:
        if proof := proof_for(event, item):
            unique_documents.setdefault(proof["url"], (proof, item))
    documents = [proof for proof, _ in unique_documents.values()]
    dates = [value for item in documents if (value := parsed_date(item["event_date"]))]
    event_date = dates[0] if dates else None
    persisted = event["triggers"]
    if documents:
        # Re-evaluate the current YAML over the already matched event and its saved primary proof.
        # Confirmed risk holds remain visible until the event pipeline withdraws the risk.
        _, source = next(iter(unique_documents.values()))
        candidate = Candidate(status="verified", event_key=source.get("event_key") or row["event_id"],
                              event_type=event["event_type"], event_date=event_date,
                              company_name=event["company_name"], inn=event["inn"],
                              description=event["description"], reason=source["candidate"].get("reason") or
                              "Подтверждённое событие", evidence=source["quote"], attributes=attrs)
        recalculated = [item.model_dump(mode="json") for item in triggers_for(candidate, catalog.values())
                        if item.type == "product"]
        persisted = [*recalculated, *(item for item in persisted if item["type"] == "risk")]
    triggers = []
    for original in persisted:
        trigger = dict(original)
        if trigger.get("type") == "product":
            rule = catalog.get(trigger.get("rule_id"))
            if not rule or rule.support == "data_required":
                continue
            trigger["product_id"] = trigger.get("product_id") or rule.product_id
            trigger["credit"] = rule.credit
            trigger["situation"] = trigger.get("situation") or rule.name
            trigger["category"] = trigger.get("category") or rule.category
            trigger["limitation"] = rule.limitation
            extra_check = CONFIGURED_CHECKS.get(rule.id)
            trigger["checks"] = list(dict.fromkeys([*trigger.get("checks", []), *([extra_check] if extra_check else [])]))
        triggers.append(trigger)
    commercial = [trigger for trigger in triggers if trigger["type"] == "product"]
    rule_ids = sorted({rid for trigger in commercial
                       for rid in [trigger["rule_id"], *trigger.get("matched_rule_ids", [])] if rid in catalog})
    default_days = policy.event_days.get(event["event_type"], policy.default_days)
    end_date = parsed_date(attrs.get("contract_end_on")) or parsed_date(attrs.get("project_end_on"))
    deadline = parsed_date(attrs.get("security_due_on"))
    application_deadline = parsed_date(attrs.get("application_deadline"))
    security_closed = fields.security_status in {"provided", "accepted", "released", "closed"}
    rule_windows = {}
    if event_date:
        for rule_id in rule_ids:
            rule = catalog[rule_id]
            if rule.product_id == "performance_guarantee" and security_closed:
                continue
            days = min(policy.rule_days.get(rule_id, default_days), (date.max - event_date).days)
            conditions_end = deadline if rule.product_id == "performance_guarantee" else None
            rule_windows[rule_id] = min(event_date + timedelta(days=days), end_date or date.max,
                                        conditions_end or date.max, application_deadline or date.max).isoformat()
    expires = max((date.fromisoformat(value) for value in rule_windows.values()), default=None)
    lifetime = max(1, (expires - event_date).days) if expires and event_date else default_days
    contract_closed = event["event_type"] in TENDER_TYPES and fields.contract_status in CLOSED_CONTRACT
    bad_stage = fields.stage in {"cancelled", "planned", "abandoned", "rejected"}
    needs_review = (not documents or not event_date or len(set(dates)) > 1 or
                    event.get("identification") != "matched" or
                    fields.company_role not in (None, "main_company", "supplier", "winner", "contractor") or
                    contract_closed or bad_stage)
    hosts = {urlsplit(item["url"]).hostname for item in documents}
    fragment_sets = {frozenset(" ".join(f["quote"].split()).casefold() for f in doc["fragments"]) for doc in documents}
    structured = any(item["structured"] or any("start" in f for f in item["fragments"]) for item in documents)
    confidence = 80 + 10 * structured + 10 * (len(hosts) > 1 and len(fragment_sets) > 1) if documents else None
    amount = numeric(attrs.get("contract_amount_rub"))
    growth = fields.changes_pct.get("revenue")
    periods = fields.financial_periods
    financial = attrs.get("channel") == "official_export" and len(periods) == 2 and (
        periods[0].unit == periods[1].unit and periods[0].year + 1 == periods[1].year
    )
    potential = (int(min(100, max(0, 50 + growth))) if documents and financial
                 and growth is not None else None)
    source_names = sorted({s["name"] for s in event.get("sources", []) if s.get("name")} |
                          {f["source_name"] for f in documents if f.get("source_name")})
    product_ids = sorted({key for trigger in commercial for entry in [trigger, *trigger.get("additional", [])]
                          if (key := entry.get("product_id"))})
    rule_products = {
        rule_id: sorted({entry["product_id"] for trigger in commercial
                         if rule_id in [trigger["rule_id"], *trigger.get("matched_rule_ids", [])]
                         for entry in [trigger, *trigger.get("additional", [])]
                         if entry.get("product_id") and (entry["product_id"] != "performance_guarantee"
                                                       or catalog[rule_id].product_id == "performance_guarantee"
                                                       or not (deadline or security_closed))})
        for rule_id in rule_windows
    }
    purchases = sorted({item["structured"]["purchase_number"] for item in documents
                        if item["structured"].get("purchase_number")})
    opportunity_key = "procurement:" + purchases[0] if len(purchases) == 1 else event["event_type"]
    summary = {
        "event_id": row["event_id"], "event_type": event["event_type"], "description": event["description"],
        "identification": event.get("identification"), "rule_ids": rule_ids,
        "rule_windows": rule_windows, "rule_products": rule_products,
        "product_ids": product_ids, "triggers": triggers, "source_names": source_names,
        "sources": event.get("sources", []),
        "has_products": bool(commercial), "attributes": attrs, "has_evidence": bool(documents),
        "opportunity_key": opportunity_key,
        "contract_closed": contract_closed, "status": "review" if needs_review else attrs.get("stage", "verified"),
        "risk": any(trigger["type"] == "risk" for trigger in triggers),
    }
    return {
        "event_id": row["event_id"], "inn": event["inn"], "event_date": event_date,
        "detected_at": row["created_at"], "valid_until": expires,
        "deadline": min((value for value in (
            deadline if "secured_tender_win" in rule_windows else None, application_deadline)
            if value), default=None),
        "amount": amount, "freshness_days": lifetime,
        "product_score": max((APPLICABILITY.get(catalog[rid].support, 0) for rid in rule_ids), default=0),
        "significance": max(
            (SIGNIFICANCE.get(t.get("priority"), 70) for t in commercial), default=0),
        "confidence": confidence, "potential": potential, "needs_review": needs_review,
        "summary": Jsonb(summary), "evidence": Jsonb(documents),
    }


def refresh_recommendations(batch_size=250):
    policy, catalog, version = load_recommendation_policy()
    with engine.begin() as conn:
        if not conn.exec_driver_sql("SELECT pg_try_advisory_xact_lock(317, hashtext(current_schema()))").scalar():
            return 0
        current = conn.scalar(text("SELECT policy_version FROM recommendation_projection_state"))
        if current != version:
            conn.execute(text("""
                INSERT INTO recommendation_dirty (event_id) SELECT event_id FROM events
                ON CONFLICT (event_id) DO UPDATE SET generation = EXCLUDED.generation
            """))
            conn.execute(text("""
                INSERT INTO recommendation_projection_state (policy_version) VALUES (:version)
                ON CONFLICT (singleton) DO UPDATE SET policy_version = EXCLUDED.policy_version
            """), {"version": version})

        queue = conn.execute(text("""
            SELECT event_id, generation FROM recommendation_dirty
            ORDER BY generation LIMIT :limit
        """), {"limit": batch_size}).mappings().all()
        if not queue:
            return 0
        ids = [row["event_id"] for row in queue]
        rows = conn.exec_driver_sql("""
            SELECT event_id, payload, created_at FROM events WHERE event_id = ANY(%s)
        """, (ids,)).mappings().all()
        proofs = defaultdict(list)
        for proof in conn.exec_driver_sql("""
            SELECT s.event_id, r.source_record_id AS document_id, r.payload AS record, s.evidence AS quote,
                   ce.candidate, ce.status AS candidate_status, ce.event_key, r.processed_at::text AS processed_at
            FROM event_sources s JOIN raw_records r ON r.id=s.raw_record_id
            JOIN company_events ce ON ce.raw_record_id=r.id
            JOIN event_state state ON state.event_id=s.event_id AND state.revision=ce.revision
            WHERE s.event_id = ANY(%s)
              AND encode(sha256(convert_to(ce.event_key,'UTF8')), 'hex')=s.event_id
            ORDER BY ce.revision DESC, r.id
        """, (ids,)).mappings():
            proofs[proof["event_id"]].append(proof)
        generations = {row["event_id"]: row["generation"] for row in queue}
        removed = set(ids) - {row["event_id"] for row in rows}
        projections, failures = [], []
        for row in rows:
            event_id = row["event_id"]
            try:
                projections.append(project_event(row, proofs[event_id], policy, catalog))
            except ValidationError as exc:
                # The event publication is retained. Remove its old projection and
                # let source or policy changes enqueue a fresh attempt.
                failure = exc.errors(include_input=False, include_context=False)[0]
                field = str(failure["loc"][0]) if failure["loc"] else "event"
                reason = f"{field}: {failure['type']}"
                logger.warning("Recommendation projection rejected for %s (%s)", event_id, reason)
                failures.append((event_id, generations[event_id], reason))
                removed.add(event_id)
        if removed:
            conn.exec_driver_sql("DELETE FROM recommendation_events WHERE event_id = ANY(%s)", (list(removed),))
        if projections:
            conn.execute(text("""
                INSERT INTO recommendation_events (event_id, inn, event_date, detected_at, valid_until, deadline,
                    amount, freshness_days, product_score, significance, confidence, potential, needs_review, summary, evidence)
                VALUES (:event_id, :inn, :event_date, :detected_at, :valid_until, :deadline,
                    :amount, :freshness_days, :product_score, :significance, :confidence, :potential,
                    :needs_review, :summary, :evidence)
                ON CONFLICT (event_id) DO UPDATE SET inn=EXCLUDED.inn, event_date=EXCLUDED.event_date,
                    detected_at=EXCLUDED.detected_at, valid_until=EXCLUDED.valid_until, deadline=EXCLUDED.deadline,
                    formed_at=now(),
                    amount=EXCLUDED.amount, freshness_days=EXCLUDED.freshness_days, product_score=EXCLUDED.product_score,
                    significance=EXCLUDED.significance,
                    confidence=EXCLUDED.confidence, potential=EXCLUDED.potential, needs_review=EXCLUDED.needs_review,
                    summary=EXCLUDED.summary, evidence=EXCLUDED.evidence
            """), projections)
        if failures:
            conn.exec_driver_sql("""
                INSERT INTO recommendation_projection_errors(event_id, generation, reason) VALUES (%s, %s, %s)
                ON CONFLICT(event_id) DO UPDATE SET
                    generation=EXCLUDED.generation, reason=EXCLUDED.reason, failed_at=now()
            """, failures)
        recovered_or_deleted = set(ids) - {event_id for event_id, _, _ in failures}
        if recovered_or_deleted:
            conn.exec_driver_sql("DELETE FROM recommendation_projection_errors WHERE event_id = ANY(%s)",
                                 (list(recovered_or_deleted),))
        # Delete only the generation we processed; an update during projection remains queued.
        conn.execute(text("DELETE FROM recommendation_dirty WHERE event_id=:event_id AND generation=:generation"),
                     [dict(row) for row in queue])
        conn.exec_driver_sql("UPDATE recommendation_projection_state SET revision=revision+1")
        return len(queue)


if __name__ == "__main__":
    while refresh_recommendations() == 250:
        pass
