"""Banking rules from the published FactScope catalog."""

import streamlit as st

from frontend.data_provider import DataUnavailable, recommendation_api
from frontend.recommendation_feed import show_featured


def show_catalog(open_rule, actions):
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

    kinds = {"all": "Все", "product": "Банковские продукты", "risk": "Риски"}
    with st.container(horizontal=True, gap="small", key="workspace_toolbar"):
        query = st.text_input("Название триггера или продукта", key="catalog_search").strip().casefold()
        kind = st.selectbox("Тип правила", kinds, format_func=kinds.__getitem__, key="catalog_type")
    rules = [rule for rule in catalog["rules"] if (kind == "all" or rule["type"] == kind)
             and query in f"{rule['name']} {rule.get('product') or ''}".casefold()]
    st.caption(f"Показано правил {len(rules)} из {len(catalog['rules'])}")
    if not rules:
        st.info("По этим условиям правил нет. Измените поиск или тип правила.")
    page_size = 12
    page = 1
    if len(rules) > page_size:
        page = st.number_input("Страница каталога", min_value=1,
                               max_value=(len(rules) - 1) // page_size + 1, step=1,
                               key=f"catalog_page_{kind}_{query}", width=190)
    with st.container(border=True, key="v5_catalog"):
        for rule in rules[(page - 1) * page_size:page * page_size]:
            with st.container(border=True, key=f"catalog_rule_{rule['id']}"):
                name, product, action = st.columns([1.2, 1, .6], vertical_alignment="center")
                with name:
                    st.subheader(rule["name"])
                    st.caption(kinds[rule["type"]])
                with product:
                    if rule.get("product"):
                        st.text(rule["product"])
                with action:
                    st.button("Подборка", key=f"catalog_pick_{rule['id']}",
                              on_click=open_rule, args=(rule["id"], rule["type"]))
