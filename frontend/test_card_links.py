import pytest
from streamlit.testing.v1 import AppTest

from frontend.studio import event_rows


def test_diagnostic_ids_survive_reordering_and_distinguish_sources_and_statuses():
    def candidate(url, status):
        return {'document_id': 'протокол:1', 'source': {'url': url}, 'candidate': {'status': status}}

    documents = [candidate('https://a.example/1', 'cancelled'), candidate('https://b.example/1', 'cancelled'),
                 candidate('https://a.example/1', 'unverified')]
    ids = [row['id'] for row in event_rows([], [], documents)]
    assert len(set(ids)) == 3
    assert [row['id'] for row in event_rows([], [], reversed(documents))] == ids[::-1]
    assert event_rows([], [], documents[1:2])[0]['id'] == ids[1]


def picker():
    return AppTest.from_string("""
import streamlit as st
from frontend.studio import event_picker

rows = [{'id': f'event:{i}', 'status': 'ok'} for i in range(12)]
card = event_picker(rows)
st.text(card['id'] if card else 'Нет выбора')
""")


def test_changed_link_in_same_session_switches_page_and_allows_manual_choice():
    app = picker().run()
    app.radio[0].set_value('event:2').run()
    app.query_params['selected'] = 'event:10'
    app.run()
    assert app.number_input[0].value == 2 and app.text[0].value == 'event:10'
    app.radio[0].set_value('event:8').run()
    assert not app.exception and app.text[0].value == 'event:8'
    app.query_params['selected'] = 'event:4'
    app.run()
    assert app.number_input[0].value == 1 and app.text[0].value == 'event:4'


@pytest.mark.parametrize('missing', ['event:unknown', 'candidate:1:протокол:1'])
def test_missing_or_ambiguous_link_never_opens_unrelated_card(missing):
    app = picker()
    app.query_params['selected'] = missing
    app.run()
    assert not app.exception and app.info and app.text[0].value == 'Нет выбора'
    app.radio[0].set_value('event:3').run()
    assert not app.exception and app.text[0].value == 'event:3'
    app.run()
    assert not app.info and app.text[0].value == 'event:3'
