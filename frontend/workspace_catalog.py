"""Banking rules from the published FactScope catalog."""

import streamlit as st

from frontend.data_provider import DataUnavailable, recommendation_api
from frontend.recommendation_feed import show_featured


def show_catalog(open_rule, actions):
    with st.container(key="studio_page_head"):
        title, tools = st.columns([2, 1], vertical_alignment="center")
        with title:
            st.title("Каталог триггеров")
            st.caption("Правила, по которым FactScope связывает события с банковскими продуктами и рисками.")
        with tools:
            actions()
    try:
        catalog = recommendation_api("/api/trigger-catalog")
    except DataUnavailable as exc:
        st.error(str(exc))
        st.button("Обновить каталог", key="catalog_retry")
        return

    try:
        featured = recommendation_api("/api/triggers/featured")
    except DataUnavailable as exc:
        st.warning(str(exc))
    else:
        show_featured(featured, catalog=True)

    kinds = {"all": "Все типы", "product": "Продажи", "risk": "Риск"}
    with st.container(border=True, key="v5_catalog"):
        with st.container(horizontal=True, gap="small", key="v5_catalog_tools"):
            query = st.text_input("Название триггера или продукта", key="catalog_search",
                                  label_visibility="collapsed", placeholder="Найти триггер или продукт",
                                  icon=":material/search:").strip().casefold()
            kind = st.selectbox("Тип правила", kinds, format_func=kinds.__getitem__, key="catalog_type",
                                label_visibility="collapsed")
        rules = [(index, rule) for index, rule in enumerate(catalog["rules"], 1)
                 if (kind == "all" or rule["type"] == kind)
                 and query in f"{rule['name']} {rule.get('product') or ''}".casefold()]
        if not rules:
            st.info("По этим условиям правил нет. Измените поиск или тип правила.")
            return

        page_size = 12
        page = 1
        if len(rules) > page_size:
            page = st.number_input("Страница каталога", min_value=1,
                                   max_value=(len(rules) - 1) // page_size + 1, step=1,
                                   key=f"catalog_page_{kind}_{query}", width=190)
        st.html('<div class="v5-catalog-heading" aria-hidden="true"><span>№</span><span>Триггер</span>'
                '<span>Банковский продукт / действие</span><span>Тип</span><span></span></div>')
        for index, rule in rules[(page - 1) * page_size:page * page_size]:
            with st.container(key=f"catalog_rule_{rule['id']}"):
                order, name, product, rule_kind, action = st.columns(5, vertical_alignment="center")
                order.caption(f"{index:02d}")
                name.subheader(rule["name"])
                product.text(rule.get("product") or "—")
                badge = "v5-catalog-risk" if rule["type"] == "risk" else ""
                rule_kind.html(f'<span class="v5-catalog-chip {badge}">{kinds[rule["type"]]}</span>')
                action.button("Подборка", key=f"catalog_pick_{rule['id']}", width="stretch",
                              on_click=open_rule, args=(rule["id"], rule["type"]))
        st.caption(f"Показано правил {len(rules)} из {len(catalog['rules'])}")
