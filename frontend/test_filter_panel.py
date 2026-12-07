from datetime import date

from streamlit.testing.v1 import AppTest


def filter_app():
    return AppTest.from_string("""
import streamlit as st
from frontend.studio import filter_panel

page = st.radio('Раздел', ['feed', 'analytics'], key='view')
if page != 'analytics':
    filter_panel({'regions': st.session_state.get('regions', ['Москва']), 'event_types': ['production_launch'],
                  'event_dates': ['2026-03-04']})
""").run()


def test_filters_reappear_after_navigation_and_can_be_cleared():
    app = filter_app()
    app.text_input(key='studio_filter_search').set_value('тест').run()
    assert any('Поиск · тест' in markup.value for markup in app.html)
    app.selectbox(key='studio_filter_region').select('Москва').run()
    assert app.session_state['studio_applied_filters'] == {'search': 'тест'}
    app.button(key='studio_apply').click().run()
    assert app.session_state['studio_applied_filters'] == {'search': 'тест', 'region': 'Москва'}

    app.radio(key='view').set_value('analytics').run()
    app.session_state['regions'] = []
    app.radio(key='view').set_value('feed').run()
    assert not app.exception
    assert app.text_input(key='studio_filter_search').value == 'тест'
    assert app.selectbox(key='studio_filter_region').value == 'Москва'
    assert any('Регион · Москва' in markup.value for markup in app.html)

    app.button(key='studio_clear_filters').click().run()
    assert not app.exception
    assert not app.text_input(key='studio_filter_search').value
    assert all(field.key != 'studio_filter_region' for field in app.selectbox)
    assert 'studio_applied_filters' not in app.session_state
    assert not app.html


def test_invalid_period_preserves_applied_filters():
    app = filter_app()
    app.selectbox(key='studio_filter_region').select('Москва').run()
    app.button(key='studio_apply').click().run()
    app.date_input(key='studio_filter_date_from').set_value(date(2026, 3, 5))
    app.date_input(key='studio_filter_date_to').set_value(date(2026, 3, 4))
    app.button(key='studio_apply').click().run()
    assert not app.exception and app.error
    assert app.session_state['studio_applied_filters'] == {'region': 'Москва'}
    app.date_input(key='studio_filter_date_from').set_value(date(2026, 3, 4))
    app.button(key='studio_apply').click().run()
    assert not app.exception and not app.error
    assert app.session_state['studio_applied_filters']['date_from'] == date(2026, 3, 4)
    assert any('04.03.2026' in markup.value for markup in app.html)
