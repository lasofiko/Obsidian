"""Obsidian Studio: API-backed Streamlit workspace."""
from collections import Counter
import csv
import io
from html import escape
from pathlib import Path
from urllib.parse import urlencode

import streamlit as st

from frontend.data_provider import (DataUnavailable, load_candidates, load_company, load_pipeline_status,
                                    load_demo_observations, load_events, load_filter_options)

LABELS = {'construction_tender_won': 'Победа в строительном тендере',
          'funding_received': 'Получение финансирования', 'production_launch': 'Запуск производства',
          'vacancy_published': 'Публикация вакансии'}
STATUSES = {'all': 'Все события', 'ok': 'Подтверждённые', 'review': 'На проверке',
            'archive': 'Архив', 'scenario': 'Материалы архива'}
BADGES = {'ok': 'Подтверждено', 'review': 'Требует проверки', 'archive': 'Отменено', 'scenario': 'Сведения'}
PAGES = {'feed': 'Лента', 'selection': 'Выборки', 'analytics': 'Аналитика'}


def label(value):
    return LABELS.get(value, value or 'Тип не установлен')


def event_rows(events, observations, candidates):
    rows = [{**e, 'id': 'event:' + e['event_id'], 'status': 'ok',
             'evidence': e.get('evidence') or []} for e in events]
    for o in observations:
        rows.append({**o, 'id': 'obs:' + o['id'], 'status': 'scenario',
                     'sources': [o['source']], 'triggers': [],
                     'evidence': [{'quote': o['evidence'], 'source_url': o['source']['url']}]})
    seen = set()
    for c in candidates:
        info = c.get('candidate', {})
        outcome = c.get('outcome')
        if outcome in {'stale', 'already_processed'}:
            continue
        status = 'archive' if info.get('status') == 'cancelled' else 'review' if info.get('status') == 'unverified' or outcome == 'winner_conflict' else None
        if not status:
            continue
        key = (c.get('document_id'), (c.get('source') or {}).get('url'), status)
        if key in seen:
            continue
        seen.add(key)
        source = c.get('source') or {}
        rows.append({**info, 'id': f'candidate:{len(seen)}:{key[0]}', 'status': status,
                     'company_name': info.get('company_name') or 'Компания не установлена',
                     'description': info.get('description') or info.get('reason'),
                     'sources': [source] if source.get('url') else [], 'triggers': [],
                     'evidence': [{'quote': info['evidence'], 'source_url': source.get('url')}] if info.get('evidence') else []})
    return rows


def load_rows(filters, archive_demo, candidates):
    source_filter = filters.get('source')
    api_filters = {k: v for k, v in filters.items() if k != 'source'}
    events = load_events('api', api_filters)
    observations = []
    if archive_demo:
        try:
            observations = load_demo_observations(api_filters)
        except DataUnavailable as exc:
            st.warning(f"Частичный результат. {exc}")
    diagnostics = []
    if not any(filters.get(k) for k in ('region', 'category', 'okved', 'rule_id', 'product', 'date_from', 'date_to')):
        query = (filters.get('search') or '').strip().casefold()
        for row in candidates:
            c = row.get('candidate', {})
            if filters.get('event_type') and c.get('event_type') != filters['event_type']:
                continue
            if query and not any(query in str(c.get(k) or '').casefold() for k in ('company_name', 'inn', 'description', 'reason')):
                continue
            diagnostics.append(row)
    rows = event_rows(events, observations, diagnostics)
    if source_filter:
        rows = [row for row in rows if any(s.get('name') == source_filter for s in row['sources'])]
    return rows


def csv_bytes(rows):
    def safe(value):
        value = str(value or '')
        return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value
    out = io.StringIO()
    writer = csv.writer(out, delimiter=';')
    writer.writerow(['Компания', 'ИНН', 'Событие', 'Статус', 'Дата', 'Регион', 'Источник', 'Продукт'])
    for row in rows:
        writer.writerow([safe(v) for v in (row.get('company_name'), row.get('inn'), label(row.get('event_type')),
                         BADGES[row['status']], row.get('event_date'), row.get('region'),
                         ', '.join(s.get('url', '') for s in row['sources']),
                         ', '.join(t.get('product') or '' for t in row['triggers']))])
    return out.getvalue().encode('utf-8-sig')


def header(page, theme, archive_demo):
    def href(**kw):
        return '?' + urlencode({'page': page, 'theme': theme, **kw})
    links = ''.join(f'<a class="{"active" if p == page else ""}" target="_self" href="{href(page=p)}">{name}</a>' for p, name in PAGES.items())
    st.html(f'''<header class="studio-top"><a class="studio-brand" href="{href(page='feed')}" target="_self">FactScope</a>
        <nav>{links}</nav><div class="studio-end"><span class="theme-switch"><a class="{'active' if theme=='light' else ''}" href="{href(theme='light')}" target="_self" aria-label="Светлая тема">☼</a><a class="{'active' if theme=='dark' else ''}" href="{href(theme='dark')}" target="_self" aria-label="Тёмная тема">☾</a></span>
        <span class="studio-mode">● {'Контрольные данные' if archive_demo else 'Данные API'}</span></div></header>''')


def hero():
    st.html('''<section class="studio-hero"><div class="studio-hero-copy"><span class="studio-eyebrow">КЕЙС ПСБ · МОНИТОРИНГ МСП</span><h1>FactScope</h1><p>Рабочее место аналитика МСП. Выберите событие, проверьте документ и соберите выборку для банка.</p><a href="#event-workspace" class="studio-cta">Открыть ленту</a></div></section>''')


def catalog(rows, statuses):
    counts = Counter(row['status'] for row in rows)
    st.html('<div class="studio-heading"><h2>События по статусу</h2><span>Выберите категорию, чтобы открыть ленту</span></div>')
    with st.container(key='studio_catalog'):
        for col, status, icon in zip(st.columns(len(statuses)), statuses, ('✓', '?', '↶', '≡')):
            with col:
                with st.container(key='category_' + status):
                    count = counts[status]
                    noun = 'событие' if count % 10 == 1 and count % 100 != 11 else 'события' if count % 10 in (2,3,4) and not 12 <= count % 100 <= 14 else 'событий'
                    if st.button(f'{icon}\n\n{STATUSES[status]}\n\n{count} {noun}  ↗', key='status_' + status, width='stretch'):
                        st.session_state['studio_status'] = status
    signals = sum(len(r['triggers']) for r in rows if r['status'] == 'ok')
    companies = len({r.get('inn') for r in rows if r['status'] == 'ok' and r.get('inn')})
    st.html(f'<div class="studio-counters"><span><b>{signals}</b> активных сигналов</span><span><b>{companies}</b> компаний с сигналами</span><span><b>{counts["review"]+counts["archive"]}</b> документов на проверке и в архиве</span></div>')


def reset():
    for key in list(st.session_state):
        if key.startswith('studio_filter_') or key in {'studio_applied_filters', 'studio_status', 'studio_selected'}:
            st.session_state.pop(key, None)


def filter_panel(options):
    search = st.text_input('Поиск по компании, ИНН', key='studio_filter_search', placeholder='Компания, ИНН', max_chars=200)
    filters = {'search': search}
    with st.expander('Фильтры', expanded=False):
        specs = [('event_type', 'Тип события', 'event_types'), ('region', 'Территория компании', 'regions'),
                 ('category', 'Категория МСП', 'categories'), ('okved', 'Отрасль / ОКВЭД', 'okveds'),
                 ('rule_id', 'Тип сигнала', 'rule_ids'), ('product', 'Банковский продукт', 'products')]
        specs.append(('source', 'Источник информации', 'sources'))
        columns = st.columns(2)
        for i, (key, title, values) in enumerate(specs):
            if options.get(values):
                with columns[i % 2]:
                    filters[key] = st.selectbox(title, [None, *options[values]], key='studio_filter_' + key,
                                                format_func=lambda v: label(v) if v else 'Все')
        if options.get('event_dates'):
            a, b = st.columns(2)
            with a:
                filters['date_from'] = st.date_input('С даты события / публикации', value=None, key='studio_filter_date_from')
            with b:
                filters['date_to'] = st.date_input('По дату события / публикации', value=None, key='studio_filter_date_to')
    a, b = st.columns(2)
    with a:
        submit = st.button('Сформировать выборку', type='primary', width='stretch')
    with b:
        st.button('Сбросить фильтры', on_click=reset, width='stretch')
    return filters, submit


@st.dialog('Источник и подтверждающая цитата', width='large')
def document_dialog(row):
    st.caption('Доступный фрагмент документа; полный текст — по ссылке на источник.')
    st.caption('Источник: ' + ', '.join(s.get('name', 'Документ') for s in row['sources']))
    for item in row['evidence']:
        st.html('<blockquote class="studio-quote">' + escape(item['quote']) + '</blockquote>')
        if item.get('source_url'):
            st.link_button('Открыть оригинал ↗', item['source_url'])
    if not row['evidence']:
        st.info('Цитата отсутствует в ответе API.')


@st.dialog('✧ Помощник аналитика', width='large')
def assistant_dialog(row):
    if row is None:
        st.info('Сначала выберите событие в ленте.')
        return
    st.caption('Контекст: ' + (row.get('company_name') or 'Компания не установлена'))
    st.caption('Детерминированное объяснение по данным карточки, без языковой модели.')
    question = st.radio('Быстрые вопросы', ['Коротко о событии', 'Почему такой сигнал?', 'Где доказательство?'])
    answers = {'Коротко о событии': row.get('description') or 'Описание не предоставлено',
               'Почему такой сигнал?': '\n'.join(t['reason'] for t in row['triggers']) or row.get('reason') or 'Рекомендация не сформирована.',
               'Где доказательство?': '\n'.join(e['quote'] for e in row['evidence']) or 'Цитата не предоставлена.'}
    st.text(answers[question])
    with st.form('studio_ask'):
        message = st.text_input('Вопрос о карточке')
        send = st.form_submit_button('Отправить')
    if send and message.strip():
        q = message.casefold()
        answer = answers['Где доказательство?'] if any(w in q for w in ('цитат', 'доказательств', 'источник')) else answers['Почему такой сигнал?'] if any(w in q for w in ('почему', 'продукт', 'сигнал')) else answers['Коротко о событии'] if any(w in q for w in ('событи', 'произош', 'кратко')) else 'Могу показать только описание, основание рекомендации и цитату из карточки.'
        st.text(answer)


def details(row):
    status = row['status']
    st.html(f'<div class="studio-detail-head"><span>КАРТОЧКА СОБЫТИЯ</span><span class="studio-badge {status}">● {BADGES[status]}</span></div>')
    st.subheader(row.get('company_name') or 'Компания не установлена')
    st.caption('ИНН ' + (row.get('inn') or 'не установлен'))
    region, okved, category = (row.get(k) for k in ('region', 'okved', 'category'))
    if status == 'ok' and row.get('inn'):
        if st.button('Сведения из реестра', key='studio_registry'):
            try:
                st.session_state['studio_registry_' + row['inn']] = load_company(row['inn'])
            except DataUnavailable as exc:
                st.error(str(exc))
        registry = st.session_state.get('studio_registry_' + row['inn']) or {}
        region, okved, category = registry.get('region') or region, registry.get('main_okved') or okved, registry.get('category') or category
    st.caption(f'Территория: {region or "не указана"} · ОКВЭД: {okved or "не указан"} · МСП: {category or "не установлена"}')
    st.markdown('**Что произошло**')
    st.text(label(row.get('event_type')))
    st.text(row.get('description') or 'Описание не предоставлено')
    if row.get('reason') and row['reason'] != row.get('description'):
        st.text(row['reason'])
    st.caption(('Дата публикации: ' if row.get('date_kind') == 'publication' else 'Дата события: ') + (row.get('event_date') or 'не указана'))
    if status == 'scenario':
        st.caption('Контрольная разметка новости' if row.get('kind') == 'news' else 'Опубликованная вакансия, не подтверждение роста найма')
    st.markdown('**Цитата из источника**')
    for item in row['evidence']:
        st.html('<blockquote class="studio-quote">' + escape(item['quote']) + '</blockquote>')
    for i, source in enumerate(row['sources']):
        st.link_button(source.get('name') or 'Первоисточник', source['url'], key=f'studio_source_{i}')
    if row['evidence'] and st.button('Открыть цитату и источник'):
        document_dialog(row)
    for trigger in row['triggers']:
        st.html('<section class="studio-recommend"><small>РЕКОМЕНДАЦИЯ</small><h4>' + escape(trigger.get('product') or 'Риск-сигнал') + '</h4><p>' + escape(trigger['reason']) + '</p></section>')
    if not row['triggers']:
        st.caption('Банковская рекомендация не сформирована.')
    else:
        st.caption('Возможную потребность в финансировании следует уточнить у компании.')
    if st.button('✧ Объяснить карточку', width='stretch'):
        assistant_dialog(row)


def analytics(rows):
    st.header('Аналитика')
    st.caption('Статистика по загруженной выборке событий и доступных результатов проверки.')
    for title, counter in [('Статусы', Counter(STATUSES[r['status']] for r in rows)),
                           ('Типы событий', Counter(label(r.get('event_type')) for r in rows)),
                           ('Регионы', Counter(r['region'] for r in rows if r.get('region'))),
                           ('ОКВЭД', Counter(r['okved'] for r in rows if r.get('okved'))),
                           ('Банковские продукты', Counter(t['product'] for r in rows for t in r['triggers'] if t.get('product')))]:
        if not counter:
            continue
        with st.container(border=True):
            st.subheader(title)
            peak = max(counter.values())
            for key, value in counter.most_common():
                st.html(f'<div class="studio-bar-row"><span>{escape(key)}</span><div><i style="width:{value/peak*100:.1f}%"></i></div><b>{value}</b></div>')


def pipeline_summary():
    try:
        run = load_pipeline_status()
    except DataUnavailable as exc:
        st.warning(str(exc))
        return
    if run is None:
        st.caption('Пока нет проходов обработки. Документы загружает плановый worker.')
    elif not run['finished_at']:
        st.caption(f"Проход №{run['id']} начат. Итог ещё не получен.")
    elif run['error']:
        st.warning(f"Проход №{run['id']} завершён с ошибкой. Обработано документов: {run['processed']}. "
                   f"Новых публикаций: {run['published']}. Диагностика доступна оператору в API.")
    elif run.get('waiting_for_registry'):
        st.info('Документы в очереди. Для сверки ИНН требуется загрузить реестр МСП.')
    else:
        st.caption(f"Последний проход №{run['id']} · обработано документов: {run['processed']} · новых публикаций: {run['published']}")


def studio(archive_demo, registry_search):
    page = st.query_params.get('page', 'feed')
    page = page if page in PAGES else 'feed'
    theme = 'dark' if st.query_params.get('theme') == 'dark' else 'light'
    st.html(f'<style>{Path(__file__).with_name("studio.css").read_text()} </style><span class="studio-theme-{theme}"></span>')
    header(page, theme, archive_demo)
    if page == 'feed':
        hero()
        if archive_demo:
            st.caption('Архивный стенд. Тендер проверен по контрольной записи МСП. Новости и вакансии показаны отдельно.')
        else:
            st.caption('Worker автоматически загружает протоколы и сверяет победителей с реестром МСП.')
        pipeline_summary()
    st.button('Обновить данные', key='studio_refresh')
    options = {}
    try:
        options = load_filter_options()
        if archive_demo:
            for key, values in load_demo_observations(options=True).items():
                options[key] = sorted(set(options.get(key, [])) | set(values))
    except DataUnavailable as exc:
        st.warning(str(exc))
    try:
        candidates = load_candidates()
    except DataUnavailable as exc:
        candidates = []
        st.warning(f"Диагностика неполна. {exc}")
    try:
        all_rows = load_rows({}, archive_demo, candidates)
        options['sources'] = sorted({s['name'] for row in all_rows for s in row['sources'] if s.get('name')})
    except DataUnavailable as exc:
        st.error(str(exc))
        return
    if page == 'feed':
        catalog(all_rows, ['ok', 'review', 'archive'] + (['scenario'] if archive_demo else []))
    if page == 'analytics':
        analytics(all_rows)
        if st.query_params.get('assistant') == '1':
            assistant_dialog(all_rows[0] if all_rows else None)
        return
    st.html('<div id="event-workspace"></div>')
    if page == 'selection':
        st.header('Конструктор целевой выборки')
        if st.radio('Режим поиска', ['События и сведения', 'Реестр МСП'], horizontal=True) == 'Реестр МСП':
            registry_search()
            return
    left, right = st.columns([1.55, 1], gap='medium')
    with left:
        with st.container(border=True, key='studio_feed'):
            st.header('Лента событий' if page == 'feed' else 'Выборка событий')
            filters, submit = filter_panel(options)
            if submit:
                if filters.get('date_from') and filters.get('date_to') and filters['date_from'] > filters['date_to']:
                    st.error('Дата начала должна предшествовать окончанию периода или совпадать с ним.')
                    return
                st.session_state['studio_applied_filters'] = {k: v for k, v in filters.items() if v}
            applied = st.session_state.get('studio_applied_filters')
            try:
                rows = load_rows(applied, archive_demo, candidates) if applied else all_rows
            except DataUnavailable as exc:
                st.error(str(exc))
                return
            statuses = [s for s in STATUSES if archive_demo or s != 'scenario']
            status = st.segmented_control('Статус событий', statuses, format_func=lambda x: STATUSES[x],
                                          default='all', key='studio_status') or 'all'
            visible = [r for r in rows if status == 'all' or r['status'] == status]
            st.download_button('Скачать CSV ↓', data=csv_bytes(visible), file_name='factscope.csv', mime='text/csv', disabled=not visible)
            if not visible:
                st.info('Подходящих событий нет. Измените фильтры.')
                selected = None
            else:
                table = [{'КОМПАНИЯ': (r.get('company_name') or 'Не установлена') + '\nИНН ' + (r.get('inn') or '—'),
                          'СОБЫТИЕ': label(r.get('event_type')), 'ДАТА': r.get('event_date') or '—', 'СТАТУС': BADGES[r['status']]} for r in visible]
                selection = st.dataframe(table, hide_index=True, width='stretch', row_height=46,
                                         on_select='rerun', selection_mode='single-row', key='studio_table_' + str(hash(tuple(r['id'] for r in visible))))
                if selection.selection.rows:
                    index = selection.selection.rows[0]
                    selected = visible[index] if index < len(visible) else visible[0]
                else:
                    selected = next((r for r in visible if r['id'] == st.query_params.get('selected')), visible[0])
                if st.session_state.get('studio_selected') != selected['id']:
                    st.session_state['studio_selected'] = selected['id']
                    st.rerun()
                st.caption(f'Показано {len(visible)} из {len(rows)} · {len({r.get("inn") or r.get("company_name") for r in visible})} компаний / субъектов')
    with right:
        with st.container(border=True, key='studio_detail'):
            if selected:
                details(selected)
            else:
                st.info('Выберите событие в ленте.')
    if st.query_params.get('assistant') == '1':
        assistant_dialog(selected)
