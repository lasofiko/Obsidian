"""Формирование сегмента компаний, затем связанных сигналов."""

from frontend.config import INDUSTRIES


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
