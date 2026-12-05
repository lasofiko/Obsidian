"""Obsidian Studio: API-backed Streamlit workspace."""
from collections import Counter
import csv
import io
import re
from html import escape
from pathlib import Path

import streamlit as st

from frontend.config import EVIDENCE_LABELS
from frontend.data_provider import (DataUnavailable, load_candidates, load_company, load_pipeline_status,
                                    load_demo_observations, load_events, load_filter_options)
from frontend.notifications import notification_panel
from frontend.sector_radar import show_sector_radar

LABELS = {'construction_tender_won': 'Победа в строительном тендере',
          'court_enforcement': 'Судебное взыскание',
          'funding_received': 'Получение финансирования', 'production_launch': 'Запуск производства',
          'vacancy_published': 'Публикация вакансии'}
STATUSES = {'all': 'Все события', 'ok': 'Подтверждённые', 'review': 'На проверке',
            'archive': 'Архив', 'scenario': 'Материалы архива'}
BADGES = {'ok': 'Подтверждено', 'review': 'Требует проверки', 'archive': 'Отменено', 'scenario': 'Сведения'}
PAGES = {'feed': 'Лента', 'selection': 'Выборки', 'sector': 'Отраслевой радар', 'analytics': 'Аналитика'}
MARKDOWN_PUNCTUATION = re.compile(r"([\\`*_\[\]<>])")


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
        needs_review = (info.get('status') == 'unverified' or outcome == 'winner_conflict'
                        or outcome == 'no_matching_rule' and info.get('event_type') == 'court_enforcement')
        status = 'archive' if info.get('status') == 'cancelled' else 'review' if needs_review else None
        if not status:
            continue
        key = (c.get('document_id'), (c.get('source') or {}).get('url'), status)
        if key in seen:
            continue
        seen.add(key)
        source = c.get('source') or {}
        proof = info.get('evidence_items') or (
            [{'quote': info['evidence'], 'source_url': source.get('url')}] if info.get('evidence') else [])
        rows.append({**info, 'id': f'candidate:{len(seen)}:{key[0]}', 'status': status,
                     'company_name': info.get('company_name') or 'Компания не установлена',
                     'description': info.get('description') or info.get('reason'),
                     'sources': [source] if source.get('url') else [], 'triggers': [],
                     'evidence': proof})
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
    def open_page(destination=None):
        st.query_params['page'] = destination or st.session_state['studio_nav']
        st.query_params.pop('assistant', None)

    def change_theme():
        st.query_params['theme'] = 'dark' if st.session_state['studio_dark'] else 'light'

    if st.session_state.get('studio_nav') != page:
        st.session_state['studio_nav'] = page
    dark = theme == 'dark'
    if st.session_state.get('studio_dark') != dark:
        st.session_state['studio_dark'] = dark

    with st.container(key='studio_top'):
        brand, nav, end = st.columns([1, 2.4, 1], gap='small', vertical_alignment='center')
        with brand:
            st.button('FactScope', key='studio_brand', on_click=open_page, args=('home',), type='tertiary')
        with nav:
            st.segmented_control('Раздел FactScope', PAGES, format_func=PAGES.__getitem__, required=True,
                                 label_visibility='collapsed', key='studio_nav', on_change=open_page, width='stretch')
        with end:
            if archive_demo:
                st.caption('Контрольные данные')
            st.toggle('Тёмная тема', key='studio_dark', on_change=change_theme)


def event_picker(rows):
    by_id = {row['id']: row for row in rows}
    ids = list(by_id)
    requested = st.session_state.get('studio_selected') or st.query_params.get('selected')
    page_size = 6
    group_key = hash(tuple(ids))

    def option_label(row_id):
        row = by_id[row_id]
        name = ' '.join((row.get('company_name') or 'Компания не установлена').split())
        event = ' '.join(label(row.get('event_type')).split())
        context = ' · '.join(part for part in (event, BADGES[row['status']], row.get('event_date')) if part)
        name = MARKDOWN_PUNCTUATION.sub(r'\\\1', name)
        context = MARKDOWN_PUNCTUATION.sub(r'\\\1', context)
        if row.get('inn'):
            name += ' · ИНН ' + row['inn']
        return f'**{name}**\n\n{context}'

    page_count = (len(ids) + page_size - 1) // page_size
    page = 1
    if page_count > 1:
        initial_page = ids.index(requested) // page_size + 1 if requested in by_id else 1
        page = st.number_input('Страница', min_value=1, max_value=page_count,
                               value=initial_page, step=1, key=f'studio_event_page_{group_key}',
                               width=168)
        st.caption(f'Страница {page} из {page_count}')

    offset = (page - 1) * page_size
    page_ids = ids[offset:offset + page_size]
    index = page_ids.index(requested) if requested in page_ids else 0
    selected = st.radio('Выберите событие', page_ids, index=index, format_func=option_label,
                        key=f'studio_events_{group_key}_{page}', label_visibility='collapsed')
    st.session_state['studio_selected'] = selected
    return by_id[selected]


def reset():
    for key in list(st.session_state):
        if key.startswith('studio_filter_') or key in {'studio_applied_filters', 'studio_status', 'studio_selected'}:
            st.session_state.pop(key, None)


def filter_panel(options):
    def apply_search():
        applied = dict(st.session_state.get('studio_applied_filters') or {})
        search = st.session_state['studio_filter_search'].strip()
        if search:
            applied['search'] = search
        else:
            applied.pop('search', None)
        st.session_state['studio_applied_filters'] = applied

    search = st.text_input('Поиск по компании или ИНН', key='studio_filter_search', placeholder='Компания или ИНН',
                           label_visibility='collapsed', max_chars=200, on_change=apply_search)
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
        submit = st.button('Сформировать выборку', type='primary', width='stretch')
        st.button('Сбросить фильтры', on_click=reset, width='stretch')
    return filters, submit


@st.dialog('Источники и подтверждающие цитаты', width='large')
def document_dialog(row):
    for i, item in enumerate(row['evidence']):
        st.caption(EVIDENCE_LABELS.get(item.get('kind'), 'Цитата из источника'))
        st.html('<blockquote class="studio-quote">' + escape(item['quote']) + '</blockquote>')
        if item.get('source_url'):
            st.link_button('Открыть оригинал ↗', item['source_url'], key=f'studio_evidence_{i}')
    if not row['evidence']:
        st.info('Цитата отсутствует в ответе API.')


@st.dialog('Помощник аналитика', width='large')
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
    source, company = st.columns([1, 1.12], gap='medium')
    evidence = row['evidence']
    sources = row['sources']
    quote = evidence[0]['quote'] if evidence else ''

    with source:
        if evidence:
            st.html(
                '<div class="event-document"><figure class="event-document-paper">'
                '<figcaption>Цитата из источника</figcaption><blockquote>'
                + escape(quote) + '</blockquote></figure></div>'
            )
            if st.button('Открыть доказательства', key='studio_open_source'):
                document_dialog(row)
        elif sources:
            st.caption('Цитата из источника пока отсутствует.')
        else:
            st.caption('Источник не указан.')
        for i, item in enumerate(sources):
            st.link_button(item.get('name') or 'Первоисточник', item['url'], key=f'studio_source_{i}')

    with company:
        company_name = row.get('company_name') or 'Компания не установлена'
        st.html(f'<div class="event-status {status}">{BADGES[status]}</div>'
                f'<h3 class="event-company">{escape(company_name)}</h3>')
        st.caption('ИНН ' + (row.get('inn') or 'не установлен'))
        st.text(label(row.get('event_type')))
        date_title = 'Дата публикации' if row.get('date_kind') == 'publication' else 'Дата события'
        st.caption(f"{date_title} · {row.get('event_date') or 'не указана'}")

        registry = {}
        if status == 'ok' and row.get('inn'):
            registry_key = 'studio_registry_' + row['inn']
            if st.button('Сведения из реестра', key='studio_registry'):
                try:
                    st.session_state[registry_key] = load_company(row['inn'])
                except DataUnavailable as exc:
                    st.error(str(exc))
            if registry_key in st.session_state and st.session_state[registry_key] is None:
                st.caption('Компания не найдена в текущем снимке реестра.')
            registry = st.session_state.get(registry_key) or {}

        facts = [('Регион', registry.get('region') or row.get('region')),
                 ('Категория МСП', registry.get('category') or row.get('category')),
                 ('ОКВЭД', registry.get('main_okved') or row.get('okved'))]
        facts_html = ''.join(f'<div><dt>{title}</dt><dd>{escape(str(value))}</dd></div>'
                             for title, value in facts if value)
        if facts_html:
            st.html(f'<dl class="event-company-facts">{facts_html}</dl>')

    description = (row.get('description') or '').strip()
    if quote and description.endswith(quote):
        description = description[:-len(quote)].rstrip()
    if description:
        st.html(f'<p class="event-description">{escape(description)}</p>')
    if row.get('reason') and row['reason'] != row.get('description'):
        st.text(row['reason'])
    if status == 'scenario':
        st.caption('Контрольная разметка новости' if row.get('kind') == 'news' else 'Опубликованная вакансия, не подтверждение роста найма')

    for trigger in row['triggers']:
        product = escape(trigger.get('product') or 'Риск-сигнал')
        reason = escape(trigger['reason'])
        heading = 'Риск-сигнал' if trigger.get('type') == 'risk' else 'Банковская рекомендация'
        st.html(f'<section class="event-offer"><small>{heading}</small>'
                f'<h4>{product}</h4><p>{reason}</p></section>')
    if any(trigger.get('type') == 'product' for trigger in row['triggers']):
        st.caption('Потребность в финансировании следует уточнить у компании.')
    elif not row['triggers']:
        st.caption('Банковская рекомендация не сформирована.')
    if st.button('Объяснить карточку', key='studio_explain'):
        assistant_dialog(row)


def analytics(rows):
    if not rows:
        st.info('В ленте пока нет записей. Распределения появятся, когда будут загружены события или результаты проверки.')
        return

    status_counts = Counter(row['status'] for row in rows)
    metrics = [
        ('Записи в ленте', len(rows), 'События и результаты проверки'),
        ('Подтверждённые события', status_counts['ok'], 'Опубликованы после проверки'),
        ('Компании с ИНН', len({r['inn'] for r in rows if r.get('inn')}), 'Разные ИНН в загруженных записях'),
        ('Карточки с рекомендацией', sum(bool(r['triggers']) for r in rows), 'Есть хотя бы одно сработавшее правило'),
    ]
    with st.container(key='studio_metrics'):
        st.html('<dl class="workspace-metrics">' + ''.join(
            f'<div><dt>{title}</dt><dd><strong>{count}</strong><small>{definition}</small></dd></div>'
            for title, count, definition in metrics) + '</dl>')

    charts = [
        ('Статусы', 'Записи по текущему статусу',
         Counter({STATUSES[key]: value for key, value in status_counts.items()})),
        ('Типы событий', 'Записи по типу события', Counter(label(r.get('event_type')) for r in rows)),
        ('Регионы', 'Записи, в которых указан регион компании', Counter(r['region'] for r in rows if r.get('region'))),
        ('ОКВЭД', 'Записи с известным кодом деятельности', Counter(r['okved'] for r in rows if r.get('okved'))),
        ('Банковские продукты', 'Число карточек с рекомендацией по каждому продукту',
         Counter(product for r in rows for product in {t['product'] for t in r['triggers'] if t.get('product')})),
    ]
    with st.container(key='studio_charts'):
        for title, caption, counter in charts:
            if not counter:
                continue
            with st.container(border=True):
                st.subheader(title)
                st.caption(caption)
                peak = max(counter.values())
                bars = [
                    f'<div class="studio-bar-row"><span>{escape(str(key))}</span>'
                    f'<div aria-hidden="true"><i style="width:{value / peak * 100:.2f}%"></i></div>'
                    f'<b>{value}</b></div>'
                    for key, value in sorted(counter.items(), key=lambda item: (-item[1], str(item[0])))
                ]
                st.html(''.join(bars[:8]))
                if len(bars) > 8:
                    with st.expander(f'Остальные категории · {len(bars) - 8}'):
                        st.html(''.join(bars[8:]))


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
    deep_link = 'selected' in st.query_params or st.query_params.get('assistant') == '1'
    page = st.query_params.get('page', 'feed' if deep_link else 'home')
    if page not in PAGES:
        page = 'home'
    theme = 'dark' if st.query_params.get('theme') == 'dark' else 'light'
    css = '\n'.join(Path(__file__).with_name(name).read_text(encoding='utf-8')
                    for name in ('studio.css', 'detail.css'))
    st.html(f'<style>{css}</style><span class="studio-theme-{theme} studio-page-{page}"></span>')
    if page == 'home':
        landing = Path(__file__).with_name('landing.html').read_text(encoding='utf-8')
        dark = theme == 'dark'
        other_theme = 'light' if dark else 'dark'
        st.html(landing.format(
            theme=theme,
            feed_url=f'?page=feed&amp;theme={theme}',
            theme_url=f'?page=home&amp;theme={other_theme}',
            theme_label='Включить светлую тему' if dark else 'Включить тёмную тему',
            theme_icon='☀' if dark else '☾',
            image_suffix='-night' if dark else '',
        ))
        return
    header(page, theme, archive_demo)
    notification_panel()
    with st.container(key='studio_section'):
        if page == 'sector':
            show_sector_radar()
        else:
            show_page(page, archive_demo, registry_search)


def show_page(page, archive_demo, registry_search):
    with st.container(key='studio_page_head'):
        heading, actions = st.columns([4, 1], vertical_alignment='center')
        with heading:
            if page == 'analytics':
                st.header('Аналитика')
                st.caption('Статистика по загруженным записям ленты.')
            elif page == 'selection':
                st.title('Выборка событий')
            else:
                st.title('Лента событий')
                pipeline_summary()
        with actions:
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
    if page == 'analytics':
        analytics(all_rows)
        if st.query_params.get('assistant') == '1':
            assistant_dialog(all_rows[0] if all_rows else None)
        return
    if page == 'selection':
        if st.radio('Режим поиска', ['События и сведения', 'Реестр МСП'], horizontal=True) == 'Реестр МСП':
            registry_search()
            return
    left, right = st.columns([1, 2.15], gap='large')
    feed = left.container(key='studio_feed')
    with feed:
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
        counts = Counter(row['status'] for row in rows)
        counts['all'] = len(rows)
        status = st.segmented_control('Статус событий', statuses,
                                      format_func=lambda value: f'{STATUSES[value]} · {counts[value]}',
                                      default='all', key='studio_status', label_visibility='collapsed') or 'all'
        visible = [r for r in rows if status == 'all' or r['status'] == status]
    results = right.container(key='studio_selection_results') if page == 'selection' else feed
    with results:
        if page == 'selection':
            companies = len({row['inn'] for row in visible if row.get('inn')})
            st.html(f'<div class="selection-summary"><h2>Результат выборки</h2>'
                    f'<p>Записей: {len(visible)} · Компаний с ИНН: {companies}</p></div>')
        if visible:
            with st.container(key='studio_event_list'):
                selected = event_picker(visible)
        else:
            st.info('Подходящих событий нет. Измените фильтры.')
            selected = None
    with feed:
        st.download_button('Скачать CSV', data=csv_bytes(visible), file_name='factscope.csv', mime='text/csv', disabled=not visible)
    if selected or page == 'feed':
        with right.container(key='studio_detail'):
            if selected:
                if st.session_state.get('studio_last_card') != selected['id']:
                    st.session_state['studio_last_card'] = selected['id']
                    st.session_state['studio_card_motion'] = not st.session_state.get('studio_card_motion', False)
                with st.container(key='studio_card'):
                    if st.session_state.get('studio_card_motion'):
                        st.html('<span class="studio-card-alternate"></span>')
                    details(selected)
            else:
                st.html('<div class="studio-empty-detail"><h3>Карточка события</h3><p>Здесь появятся данные компании, цитата и ссылка на источник.</p></div>')
    if st.query_params.get('assistant') == '1':
        assistant_dialog(selected)
