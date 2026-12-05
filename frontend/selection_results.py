"""Paginated selection overview with explicit drill-down into a single record."""
from html import escape

import streamlit as st


PAGE_SIZE = 10


def _open_record(group, row_id, page):
    st.session_state['studio_selection_open'] = (group, row_id, page)


def _back_to_results(page_key, page):
    st.session_state.pop('studio_selection_open', None)
    st.session_state[page_key] = page


def selection_results(visible, *, csv_export, event_label, status_labels):
    """Render the filtered records and return the explicitly opened record, if any."""
    group = hash(tuple(row['id'] for row in visible))
    page_key = f'studio_selection_page_{group}'
    opened = st.session_state.get('studio_selection_open')
    if opened and opened[0] != group:
        st.session_state.pop('studio_selection_open')
        opened = None

    with st.container(key='studio_selection_results'):
        companies = len({row['inn'] for row in visible if row.get('inn')})
        with st.container(key='studio_result_toolbar', horizontal=True, vertical_alignment='center'):
            st.html(f'<div class="selection-summary"><h2>Результат выборки</h2>'
                    f'<p>Записей: {len(visible)} · Компаний с ИНН: {companies}</p></div>',
                    width='content')
            st.download_button('Скачать CSV', data=csv_export(visible), file_name='factscope.csv',
                               mime='text/csv', disabled=not visible, key='studio_selection_download')

        if not visible:
            st.info('Подходящих событий нет. Измените фильтры.')
            return None

        if opened:
            _, row_id, page = opened
            st.button('К списку', on_click=_back_to_results, args=(page_key, page),
                      key='studio_selection_back')
            return next(row for row in visible if row['id'] == row_id)

        page_count = (len(visible) + PAGE_SIZE - 1) // PAGE_SIZE
        page = 1
        if page_count > 1:
            page = st.number_input(f'Страница из {page_count}', min_value=1, max_value=page_count,
                                   key=page_key, width=160)
        offset = (page - 1) * PAGE_SIZE
        with st.container(key='studio_result_list'):
            for row in visible[offset:offset + PAGE_SIZE]:
                name = row.get('company_name') or 'Компания не установлена'
                inn = row.get('inn')
                identifier = f'ИНН {inn}' if inn else 'ИНН не установлен'
                event = event_label(row.get('event_type'))
                status = status_labels[row['status']]
                date = row.get('event_date')
                date_markup = ''
                if date:
                    prefix = 'Публикация' if row.get('date_kind') == 'publication' else 'Дата события'
                    date_markup = f'<small>{prefix} · {escape(str(date))}</small>'
                with st.container(horizontal=True, vertical_alignment='center'):
                    st.html(f'<dl class="selection-entry"><div><dt>Компания</dt>'
                            f'<dd><strong>{escape(name)}</strong><small>{escape(identifier)}</small></dd></div>'
                            f'<div><dt>Событие</dt><dd>{escape(event)}{date_markup}</dd></div>'
                            f'<div><dt>Статус</dt><dd>{escape(status)}</dd></div></dl>')
                    st.button('Открыть', help=f'Открыть карточку · {name} · {event}',
                              on_click=_open_record, args=(group, row['id'], page),
                              key=f"studio_open_result_{row['id']}")
    return None
