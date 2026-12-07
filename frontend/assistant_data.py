"""Tables and charts generated from the same records as the FactScope workspace."""
from collections import Counter
from html import escape
import re

import altair as alt
import pandas as pd
import streamlit as st

from frontend.company_card import format_date, industry_label, safe_source
from frontend.data_provider import recommendation_api

RECOMMENDATION_LIMIT = 20
GROUPINGS = {
    "Тип события": ("по тип", "по видам", "по событиям"),
    "Регион": ("по регион",),
    "Статус": ("по статус",),
    "Отрасль": ("по отрасл", "по оквэд"),
    "Месяц": ("по месяц", "по дат", "динамик"),
    "Банковский продукт": ("по продукт", "по банковским продукт"),
}
TABLE_REQUEST = re.compile(r"\bтабли(?:ц|ч)\w*")
CHART_REQUEST = re.compile(r"\b(?:диаграмм|график|гистограмм)\w*")
INN = re.compile(r"\b(?:\d{10}|\d{12})\b")
NUMBER_COLUMNS = {"ИНН", "Приоритет, из 100", "Компаний", "Событий"}


def _document_sources(evidence):
    sources = []
    for document in evidence:
        url = safe_source(document.get("url") or document.get("source_url"))
        if not url:
            continue
        quote = document.get("quote") or next(
            (fragment["quote"] for fragment in document.get("fragments", []) if fragment.get("quote")),
            None,
        )
        sources.append({
            "name": document.get("source_name") or document.get("name") or "Первоисточник",
            "source_url": url,
            "quote": quote,
        })
    return sources


def _answer_sources(records, overview):
    if overview:
        return [{"name": "Подборка рекомендаций FactScope"}]
    documents = {}
    for row in records:
        for source in row["sources"]:
            url = source["source_url"]
            if url not in documents or (source["quote"] and not documents[url]["quote"]):
                documents[url] = source
    return list(documents.values())


def _records(context, token, *, factual_event):
    # Import the workspace presentation rules here because its entry points also open the chat.
    from frontend.recommendation_feed import STAGES, _applicable_products
    from frontend.studio import BADGES, label

    overview = not context.get("events") and not context.get("company_name")
    if overview:
        page = recommendation_api("/api/recommendations", params={"limit": RECOMMENDATION_LIMIT}, token=token)
        rows = page["items"]
        scope = f"Компании по приоритету · показано {len(rows)} из {page['total']}."
        if as_of := page.get("as_of"):
            scope += f" Срез на {format_date(as_of)}."
    else:
        rows = context.get("events", [])
        scope = f"Открытая карточка · событий {len(rows)}."

    records = []
    for row in rows:
        summary = row.get("summary", row)
        status = row.get("status", summary.get("status"))
        confirmed = not row.get("needs_review") and status not in {"review", "archive", "scenario"}
        evidence = row.get("evidence") or []
        has_evidence = summary.get("has_evidence") if overview else bool(evidence)
        hold = row.get("hold") or context.get("hold")
        if "active_products" in row:
            active = has_evidence and row.get("eligible") and not hold
            products = _applicable_products(summary.get("triggers", []), row["active_products"],
                                            row.get("active_rules")) if active else []
        elif factual_event and status == "ok" and evidence:
            products = [
                item for trigger in summary.get("triggers", []) if trigger.get("type") == "product"
                for item in (trigger, *trigger.get("additional", []))
            ]
        else:
            products = []
        product_names = sorted({item["product"] for item in products
                                if item.get("product") and (factual_event or not item.get("blocked"))})
        sources = _document_sources(evidence)
        datestring = row.get("event_date") or summary.get("event_date")
        region = row.get("region") or summary.get("region") or context.get("region")
        okved = row.get("okved") or summary.get("okved") or context.get("okved")
        records.append({
            "Компания": row.get("company_name") or context.get("company_name"),
            "ИНН": row.get("company_id") or row.get("inn") or context.get("inn"),
            "Событие": label(summary.get("event_type")),
            "Тип события": label(summary["event_type"]) if summary.get("event_type") else None,
            "Дата события": format_date(datestring) if datestring else None,
            "Месяц": str(datestring)[:7] if datestring else None,
            "Регион": region,
            "Отрасль": industry_label(okved),
            "Статус": BADGES.get(status) or (STAGES.get(status) if confirmed else "Требует проверки"),
            "Приоритет, из 100": row.get("score"),
            "Банковский продукт": product_names,
            "Источник": sources[0]["source_url"] if sources else None,
            "sources": sources,
        })
    return records, scope, overview


def make_data_reply(question, context, *, token=None, previous=None):
    """Return a display-ready answer for a data request, or None for a text question."""
    query = " ".join(question.casefold().replace("ё", "е").split())
    group = next((name for name, phrases in GROUPINGS.items() if any(phrase in query for phrase in phrases)), None)
    if CHART_REQUEST.search(query):
        kind = "chart"
    elif TABLE_REQUEST.search(query):
        kind = "table"
    elif previous and group and query.startswith(("а ", "теперь ", "по ")):
        kind = previous["kind"]
    else:
        return None

    context_inn = context.get("inn")
    if any(value != context_inn for value in INN.findall(query)):
        return {"text": "Откройте карточку компании с этим ИНН, чтобы построить отчёт по её данным."}

    factual_event = bool(context.get("event_id") and not context.get("recommendation_id"))
    product_column = "Продукт по правилу" if factual_event else "Банковский продукт"
    records, scope, overview = _records(context, token, factual_event=factual_event)
    if not records:
        return {"text": "Сейчас нет активных коммерческих рекомендаций. В разделе «Лента» можно посмотреть "
                        "опубликованные события, в том числе риск-сигналы." if overview else
                        "В открытой карточке пока нет событий для сравнения."}
    if kind == "chart":
        group = group or "Тип события"

    if group:
        counts = Counter()
        included = []
        for row in records:
            if value := row[group]:
                values = value if group == "Банковский продукт" else [value]
                counts.update(values)
                included.append(row)
        if not counts:
            return {"text": f"В загруженных записях нет данных для группировки «{group.lower()}»."}
        unit = "Компаний" if overview else "Событий"
        ordered = sorted(counts, key=None if group == "Месяц" else lambda name: (-counts[name], name))
        display_group = product_column if group == "Банковский продукт" else group
        rows = [{display_group: name, unit: counts[name]} for name in ordered]
        text = scope
        if len(included) < len(records):
            text += f" В расчёте {len(included)} из {len(records)} записей."
        if group == "Банковский продукт":
            text += " Одна запись может относиться к нескольким банковским продуктам."
        return {"text": text, "sources": _answer_sources(included, overview), "artifact": {
            "kind": kind, "title": f"Распределение · {display_group.lower()}", "rows": rows,
            "group": display_group, "unit": unit,
        }}

    if overview:
        columns = ["Компания", "ИНН", "Событие", "Регион", "Приоритет, из 100", "Дата события"]
    else:
        columns = ["Событие", "Дата события", "Статус", "Банковский продукт"]
        columns.extend(name for name in ("Регион", "Отрасль", "Источник") if any(row[name] for row in records))
    rows = []
    for record in records:
        row = {name: record[name] for name in columns}
        if "Банковский продукт" in row:
            row[product_column] = ", ".join(row.pop("Банковский продукт")) or None
        rows.append(row)
    return {"text": scope, "sources": _answer_sources(records, overview), "artifact": {
        "kind": kind, "title": "Компании из рекомендованной подборки" if overview else "События открытой карточки",
        "rows": rows,
    }}


def _render_table(title, rows):
    def cell(column, value):
        if column == "Источник":
            url = safe_source(value)
            content = (f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">'
                       'Открыть источник</a>') if url else ""
        elif isinstance(value, float):
            content = escape(f"{value:g}".replace(".", ","))
        else:
            content = escape(str(value)) if value is not None else ""
        if not content:
            content = '<span class="assistant-data-empty" aria-label="Нет данных">—</span>'
        alignment = ' class="assistant-data-number"' if column in NUMBER_COLUMNS else ""
        return f"<td{alignment}>{content}</td>"

    heading = "".join(f'<th scope="col">{escape(column)}</th>' for column in rows[0])
    body = "".join("<tr>" + "".join(cell(column, value) for column, value in row.items()) + "</tr>" for row in rows)
    safe_title = escape(title, quote=True)
    st.html(f'<div class="assistant-data-table" role="region" aria-label="{safe_title}" tabindex="0">'
            f"<table><caption>{safe_title}</caption><thead><tr>{heading}</tr></thead><tbody>{body}</tbody></table></div>")


def render_data_artifact(artifact, *, key):
    if artifact["kind"] == "table":
        _render_table(artifact["title"], artifact["rows"])
        return

    data = pd.DataFrame(artifact["rows"])
    group, unit = artifact["group"], artifact["unit"]
    st.caption(artifact["title"])
    dark = st.query_params.get("theme") == "dark"
    foreground, line, bar = ("#d5d4d0", "#48494c", "#e89a6a") if dark else ("#394561", "#dce4f1", "#414e78")
    chart = (alt.Chart(data, description=artifact["title"])
             .mark_bar(color=bar, cornerRadiusEnd=3)
             .encode(x=alt.X(unit, type="quantitative", axis=alt.Axis(tickMinStep=1, format="d")),
                     y=alt.Y(group, type="nominal", sort=data[group].tolist(),
                             axis=alt.Axis(title=None, labelLimit=alt.ExprRef(expr="width < 400 ? 140 : 240"))),
                     tooltip=[alt.Tooltip(group, type="nominal"), alt.Tooltip(unit, type="quantitative")])
             .properties(height=max(90, 28 * len(data)), background="transparent")
             .configure_axis(labelColor=foreground, titleColor=foreground, gridColor=line,
                             domainColor=line, tickColor=line, labelFontSize=12)
             .configure_view(stroke=None))
    largest = max(artifact["rows"], key=lambda row: row[unit])
    st.altair_chart(chart, theme=None, width="stretch", key=key,
                    alt=f"{artifact['title']}. Наибольшее значение — {largest[group]} ({largest[unit]}).")
    with st.expander("Данные диаграммы"):
        _render_table("Значения на диаграмме", artifact["rows"])
