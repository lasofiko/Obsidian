"""Shared V5 presentation for event and company summaries."""

from html import escape
import re

import streamlit as st


def workspace_summary(title, *, meta=(), event=None, description=None, product=None,
                      product_label=None, reason=None, status=(), score=None, compact=False):
    def line(values):
        return " · ".join(escape(str(value)) for value in values if value)

    words = re.findall(r"[^\W_]+", title)
    if words and words[0].upper() in {"ООО", "АО", "ИП", "ПАО", "ОАО", "ЗАО"}:
        words = words[1:]
    initials = "".join(word[0] for word in words[:2]).upper() or "—"
    description_html = (f'<p class="v5-card-summary">{escape(description)}</p>'
                        if description and not compact else "")
    meta_html = f'<p class="v5-card-meta">{line(meta)}</p>' if any(meta) else ""
    event_html = f'<p class="v5-event-title">{escape(event)}</p>' if event else ""
    product_html = ""
    if product:
        detail = f'<p>{escape(reason)}</p>' if reason and not compact else ""
        hint = f'<small>{escape(product_label)}</small>' if product_label else ""
        product_html = f'<div class="v5-product">{hint}<strong>{escape(product)}</strong>{detail}</div>'
    if score is not None:
        fill = min(100, max(0, score))
        score_html = (
            f'<strong class="v5-score" title="Приоритет из 100">{score:g}</strong>'
            f'<span class="v5-score-track" aria-hidden="true"><i style="width:{fill:g}%"></i></span>'
        )
    else:
        score_html = ""
    status_html = "".join(f"<p>{line((value,))}</p>" for value in status if value)
    mode = " v5-compact" if compact else ""
    st.html(f'<div class="v5-card-row{mode}"><div class="v5-card-main">'
            f'<span class="v5-company-mark" aria-hidden="true">{escape(initials)}</span><div>'
            f'<h3 class="v5-card-title">{escape(title)}</h3>{meta_html}{event_html}{description_html}</div></div>'
            f'{product_html}<div class="v5-card-status">{score_html}{status_html}</div></div>')


def view_mode(key):
    icons = {"Карточки": ":material/view_agenda:", "Компактный список": ":material/table_rows:"}
    return st.segmented_control("Вид выдачи", ["Карточки", "Компактный список"],
                                default="Карточки", required=True, key=key, label_visibility="collapsed",
                                format_func=lambda mode: f"{icons[mode]} {mode}")
