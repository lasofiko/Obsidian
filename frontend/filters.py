"""Формирование сегмента компаний, затем связанных сигналов."""

from frontend.config import INDUSTRIES


def select_clients(events, search="", event_type=None, *, include_risks=False):
    """Group matching product events by company INN."""
    query = search.strip().casefold()
    companies = {}
    for event in events:
        if event_type and event["event_type"] != event_type:
            continue
        if query and query not in event["company_name"].casefold() and query not in event["inn"]:
            continue
        products = [t for t in event["triggers"] if (t["type"] == "product" and t.get("product"))
                    or (include_risks and t["type"] == "risk")]
        if not products:
            continue
        company = companies.setdefault(event["inn"], {"name": event["company_name"], "inn": event["inn"], "events": {}, "region": event.get("region"), "okved": event.get("okved"), "category": event.get("category")})
        company["events"][event["event_id"]] = {**event, "triggers": products}
    return [{**company, "events": list(company["events"].values())} for company in companies.values()]


def matches(row, filters, fields):
    return all(not filters.get(field) or row[field] in filters[field] for field in fields)


def select_data(companies, events, triggers, filters):
    query = filters.get("search", "").strip().casefold()
    segment = {
        c["company_id"]: c for c in companies
        if matches(c, filters, ("okved", "region", "category"))
        and (not query or query in c["name"].casefold() or query in c["inn"])
    }
    event_index = {}
    for event in events:
        if event["company_id"] not in segment or not matches(event, filters, ("event_type",)):
            continue
        source_count = len({source["source_id"] for source in event["sources"]})
        if filters.get("start") and event["event_date"] < filters["start"]:
            continue
        if filters.get("end") and event["event_date"] > filters["end"]:
            continue
        if filters.get("min_sources") and source_count < filters["min_sources"]:
            continue
        event_index[event["event_id"]] = {
            **event, "source_count": source_count,
            "source": " | ".join(dict.fromkeys(source["url"] for source in event["sources"])),
        }
    signals = {}
    for trigger in triggers:
        event = event_index.get(trigger["event_id"])
        if event and matches(trigger, filters, ("recommendation", "signal_type")):
            company = segment[event["company_id"]]
            signals[trigger["trigger_id"]] = {**company, **event, **trigger}
    company_ids = {row["company_id"] for row in signals.values()}
    return {
        "segment": list(segment.values()),
        "companies": [c for key, c in segment.items() if key in company_ids],
        "signals": list(signals.values()),
        "sales": [row for row in signals.values() if row["signal_type"] == "Продажи"],
        "risks": [row for row in signals.values() if row["signal_type"] == "Риски"],
    }


def display_rows(rows, columns):
    result = []
    for row in rows:
        values = dict(row)
        code = row["okved"]
        values["okved"] = f"{code} — {INDUSTRIES.get(code, code)}"
        result.append({label: values[key] for key, label in columns.items()})
    return result
