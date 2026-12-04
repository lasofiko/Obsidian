import os

import requests
import streamlit as st

st.set_page_config(page_title="Obsidian · События МСП")
st.title("События компаний МСП")
st.button("Обновить ленту")
try:
    response = requests.get(os.getenv("API_URL", "http://localhost:8000") + "/events", timeout=8)
    response.raise_for_status()
except requests.RequestException:
    st.error("Не удалось загрузить ленту. Проверьте доступность API.")
    st.stop()

events = response.json()
if not events:
    st.info("Подтверждённых событий пока нет.")
for event in events:
    with st.container(border=True):
        st.subheader(event["company_name"])
        st.caption(f'ИНН {event["inn"]}')
        st.text(event["description"])
        for trigger in event["triggers"]:
            st.write(trigger["reason"])
        for source in event["sources"]:
            st.link_button(source["name"], source["url"])
