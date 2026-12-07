"""Apply the current company's verified risk signals to recommendation read models."""
from copy import deepcopy


def enrich_events(conn, events):
    if not events:
        return []
    inns = list({event["inn"] for event in events})
    rows = conn.exec_driver_sql("""
        SELECT e.payload->>'inn', t.payload FROM triggers t JOIN visible_events e USING(event_id)
        WHERE t.payload->>'type'='risk' AND e.payload->>'inn'=ANY(%s)
    """, (inns,)).all()
    risks = {}
    holds = set()
    for inn, trigger in rows:
        risks.setdefault(inn, set()).add(trigger.get("situation") or trigger.get("product") or trigger["reason"])
        if trigger.get("risk_hold"):
            holds.add(inn)
    result = []
    credit_names = set()
    if holds:
        from backend.rules import load_catalog

        credit_names = {p.name for p in load_catalog().products.values() if p.credit}
    for original in events:
        event = deepcopy(original)
        inn = event["inn"]
        event["risk_review"] = sorted(risks.get(inn, ()))
        # Older payloads lack product IDs; recover the existing primary product metadata.
        if inn in holds:
            for trigger in event["triggers"]:
                if trigger["type"] == "product":
                    trigger["blocked"] = bool(trigger.get("credit") or trigger.get("product") in credit_names)
                    for recommendation in trigger.get("additional", []):
                        recommendation["blocked"] = bool(recommendation.get("credit"))
        result.append(event)
    return result
