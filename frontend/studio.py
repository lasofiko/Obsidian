"""Obsidian Studio: API-backed Streamlit workspace."""
from collections import Counter
import csv
import io
import json
import re
from hashlib import sha256
from html import escape
from pathlib import Path

import streamlit as st

from frontend.company_card import expandable_card, format_date, industry_label, source_link
from frontend.company_contacts import company_contacts
from frontend.config import EVIDENCE_LABELS, PAYMENT_EVENT_LABELS
from frontend.factscope_ai import agent_dialog
from frontend.recommendation_feed import manager_account, open_catalog_rule, show_recommendations
from frontend.data_provider import (DataUnavailable, load_candidates, load_company, load_event, load_pipeline_status,
                                    load_demo_observations, load_events, load_filter_options)
from frontend.notifications import notification_panel
from frontend.sector_radar import show_sector_radar
from frontend.workspace_admin import ADMIN_PAGES, show_admin
from frontend.workspace_cards import view_mode, workspace_summary
from frontend.workspace_catalog import show_catalog


LABELS = {'construction_tender_won': 'Победа в строительном тендере',
          'court_enforcement': 'Судебное взыскание',
          'funding_received': 'Получение финансирования', 'production_launch': 'Запуск производства',
          'vacancy_published': 'Публикация вакансии',
          'business_opening': 'Развитие бизнеса', 'production_expansion': 'Расширение производства',
          'new_sales_channel': 'Новый канал продаж', 'large_contract_signed': 'Контракт',
          'tender_won': 'Победа в тендере', 'industry_support': 'Отраслевая поддержка',
          'foreign_trade': 'Внешнеэкономическая деятельность', 'hiring_growth': 'Расширение штата',
          'corporate_restructuring': 'Реорганизация', 'tax_issue': 'Налоговые проблемы',
          'company_registration': 'Регистрация компании', 'financial_statement': 'Финансовая отчётность',
          'bankruptcy_filing': 'Заявление о банкротстве', 'supplier_registry': 'РНП',
          'procurement_activity': 'Участие в закупке', **PAYMENT_EVENT_LABELS}
STATUSES = {'all': 'Все события', 'ok': 'Подтверждённые', 'review': 'На проверке',
            'archive': 'Архив', 'scenario': 'Материалы архива'}
BADGES = {'ok': 'Подтверждено', 'review': 'Требует проверки', 'archive': 'Отменено', 'scenario': 'Сведения'}
PAGES = {'recommendations': 'Рекомендации', 'feed': 'Лента', 'sector': 'Отраслевой радар', 'analytics': 'Аналитика'}
WORKSPACE_PAGES = {*PAGES, *ADMIN_PAGES, 'companies', 'triggers'}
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
        fingerprint = sha256(json.dumps(key, ensure_ascii=False).encode('utf-8')).hexdigest()
        rows.append({**info, 'id': f'candidate:{fingerprint}', 'status': status,
                     'candidate_reference': c.get('reference'), 'document_id': c.get('document_id'),
                     'candidate_source': source.get('name'),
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
    advanced = ('priority', 'signal_type', 'trigger_category', 'has_risk')
    if archive_demo and not any(filters.get(k) is not None for k in advanced):
        try:
            observations = load_demo_observations(api_filters)
        except DataUnavailable as exc:
            st.warning(f"Частичный результат. {exc}")
    diagnostics = []
    if not any(filters.get(k) for k in ('region', 'category', 'okved', 'rule_id', 'product', 'date_from', 'date_to', *advanced)):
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
                         ', '.join(('Приостановлено: ' if p.get('blocked') else '') + (p.get('product') or '')
                                   for t in row['triggers'] for p in (t, *t.get('additional', []))))])
    return out.getvalue().encode('utf-8-sig')


def _workspace_page(destination):
    st.query_params['page'] = destination
    st.query_params.pop('assistant', None)
    if destination != 'feed':
        st.query_params.pop('selected', None)
    if destination != 'sector':
        st.query_params.pop('program', None)


def header(page, theme):
    def open_page(destination=None):
        destination = destination or st.session_state.get(nav_key)
        if not destination:
            return
        _workspace_page(destination)

    def change_theme():
        st.query_params['theme'] = 'dark' if st.session_state['studio_dark'] else 'light'

    admin = page in ADMIN_PAGES
    links = ADMIN_PAGES if admin else PAGES
    nav_page = page if page in links else None
    nav_key = 'studio_admin_nav' if admin else 'studio_nav'
    if st.session_state.get(nav_key) != nav_page:
        st.session_state[nav_key] = nav_page
    dark = theme == 'dark'
    if st.session_state.get('studio_dark') != dark:
        st.session_state['studio_dark'] = dark

    with st.container(horizontal=True, vertical_alignment='center', key='studio_top'):
        st.button('FactScope', key='studio_brand', on_click=open_page, args=('home',), type='tertiary')
        with st.container(key='workspace_header_nav'):
            st.segmented_control('Раздел FactScope', links, format_func=links.__getitem__, required=page in links,
                                 label_visibility='collapsed', key=nav_key, on_change=open_page, width='content')
        with st.container(horizontal=True, horizontal_alignment='right', vertical_alignment='center',
                          key='workspace_utilities'):
            st.button('Администратор' if admin else 'Менеджер', key='studio_role',
                      help='Открыть кабинет менеджера' if admin else 'Открыть кабинет администратора',
                      on_click=open_page, args=('recommendations' if admin else 'admin-queue',))
            st.toggle('Тёмная тема', key='studio_dark', on_change=change_theme)


def page_heading(page, archive_demo):
    title = {
        'recommendations': 'Рекомендации для вас', 'feed': 'Все бизнес-события',
        'companies': 'Компании', 'sector': 'Отраслевой радар', 'analytics': 'Аналитика',
        'triggers': 'Каталог триггеров',
    }[page]
    with st.container(horizontal=True, vertical_alignment='bottom', key='studio_page_head'):
        with st.container(key='workspace_title'):
            if page == 'analytics':
                st.header(title)
            else:
                st.title(title)
        with st.container(horizontal=True, width='content', key='v5_page_actions'):
            manager_account(label)
            if st.button('FactScope AI', icon=':material/auto_awesome:', key='recommendations_ai'):
                st.query_params.pop('assistant', None)
                agent_dialog()
    if archive_demo:
        st.html('<div class="workspace-demo-note"><span aria-hidden="true">ⓘ</span> Контрольные данные демонстрационного стенда</div>')


def event_picker(rows):
    by_id = {row['id']: row for row in rows}
    ids = list(by_id)
    linked = st.query_params.get('selected')
    link_changed = linked != st.session_state.get('studio_last_link')
    requested = linked if linked is not None else st.session_state.get('studio_selected')
    unavailable = linked is not None and linked not in by_id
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
        page_key = f'studio_event_page_{group_key}'
        if link_changed or page_key not in st.session_state:
            st.session_state[page_key] = initial_page
        page = st.number_input('Страница', min_value=1, max_value=page_count,
                               step=1, key=page_key, width=168)
        st.caption(f'Страница {page} из {page_count}')

    offset = (page - 1) * page_size
    page_ids = ids[offset:offset + page_size]
    labels = {row_id: option_label(row_id) for row_id in page_ids}
    repetitions = Counter(labels.values())
    for position, row_id in enumerate(page_ids, offset + 1):
        if repetitions[labels[row_id]] > 1:
            labels[row_id] += f' · Запись {position}'
    choice_key = f'studio_events_{group_key}_{page}'
    if link_changed or choice_key not in st.session_state:
        fallback = None if unavailable else page_ids[0]
        st.session_state[choice_key] = requested if requested in page_ids else fallback
    selected = st.radio('Выберите событие', page_ids, index=None, format_func=labels.__getitem__,
                        key=choice_key, label_visibility='collapsed')
    st.session_state['studio_selected'] = selected
    if unavailable and selected is None:
        # A legacy document ID alone does not distinguish its source or status.
        if re.fullmatch(r'candidate:\d+:.*', linked):
            st.info('Ссылка на карточку устарела. Выберите нужную запись в списке.')
        else:
            st.info('Карточка по ссылке отсутствует в текущей выборке. Проверьте фильтры или выберите другую запись.')
    if linked is not None and selected is not None and selected != linked:
        st.query_params['selected'] = selected
    st.session_state['studio_last_link'] = st.query_params.get('selected')
    return by_id.get(selected)


FILTER_FIELDS = (
    ('event_type', 'Тип события', 'event_types'),
    ('region', 'Регион', 'regions'),
    ('product', 'Банковский продукт', 'products'),
    ('category', 'Категория МСП', 'categories'),
    ('okved', 'ОКВЭД', 'okveds'),
    ('source', 'Источник', 'sources'),
    ('rule_id', 'Правило', 'rule_ids'),
    ('trigger_category', 'Категория триггера', 'trigger_categories'),
    ('priority', 'Приоритет', 'priorities'),
    ('signal_type', 'Тип сигнала', 'signal_types'),
    ('has_risk', 'Риски компании', 'risk_presence'),
)


def reset():
    for key in list(st.session_state):
        if key.startswith(('studio_filter_', 'studio_events_', 'studio_event_page_', 'v5_event_')) or key in {
            'studio_applied_filters', 'studio_status', 'studio_status_value', 'studio_selected',
        }:
            st.session_state.pop(key, None)


def apply_quick_filter(field):
    applied = dict(st.session_state.get('studio_applied_filters', {}))
    value = st.session_state['studio_filter_' + field]
    if field == 'search':
        value = value.strip()
    if value:
        applied[field] = value
    else:
        applied.pop(field, None)
    st.session_state['studio_applied_filters'] = applied


def filter_panel(options, *, quick=False, toolbar=None):
    applied = st.session_state.get('studio_applied_filters', {})
    # Streamlit discards a widget's value on a page where the widget is absent.
    for field, value in applied.items():
        st.session_state.setdefault('studio_filter_' + field, value)

    rule_labels = dict(item.split('|', 1) for item in options.get('rule_labels', []) if '|' in item)
    labels = {'high': 'Высокий', 'medium': 'Средний', 'low': 'Низкий', 'product': 'Коммерческая возможность',
              'risk': 'Риск', 'procurement': 'Закупки', 'business': 'Развитие бизнеса', 'production': 'Производство',
              'commerce': 'Торговля', 'finance': 'Финансы', 'foreign_trade': 'ВЭД', 'support': 'Поддержка',
              'employment': 'Персонал', 'true': 'Есть риск-сигналы', 'false': 'Нет выявленных риск-сигналов'}
    display = lambda value: rule_labels.get(value, labels.get(value, label(value)))
    choices = {}
    for field, _, options_key in FILTER_FIELDS:
        values = list(options.get(options_key) or [])
        previous = applied.get(field)
        if previous and previous not in values:
            values.append(previous)
        if values:
            choices[field] = values
    fields = [(key, title) for key, title, _ in FILTER_FIELDS if key in choices]
    has_period = bool(options.get('event_dates') or applied.get('date_from') or applied.get('date_to'))
    quick_fields = [(field, title) for field, title in fields if quick and field in ('region', 'okved')]
    advanced_fields = [item for item in fields if item not in quick_fields]
    filters = {}

    if toolbar is None:
        toolbar = st.container(horizontal=True, gap='small', key='workspace_toolbar')
    with toolbar:
        search = st.text_input('Название компании или ИНН', key='studio_filter_search',
                               placeholder='Название компании или ИНН', max_chars=200,
                               on_change=apply_quick_filter, args=('search',),
                               label_visibility='collapsed' if quick else 'visible',
                               icon=':material/search:').strip()
        if search:
            filters['search'] = search
        for field, title in quick_fields:
            value = st.selectbox(title, [None, *choices[field]], key='studio_filter_' + field,
                                 format_func=lambda value, key=field: (
                                     (industry_label(value) if key == 'okved' else display(value)) if value else title),
                                 label_visibility='collapsed', placeholder=title, on_change=apply_quick_filter, args=(field,))
            if value:
                filters[field] = value

    def select_fields(items):
        if not items:
            return
        columns = st.columns(2) if len(items) > 1 else [st.container()]
        for i, (field, title) in enumerate(items):
            value = columns[i % len(columns)].selectbox(
                title, [None, *choices[field]], key='studio_filter_' + field,
                format_func=lambda value: display(value) if value else 'Все',
            )
            if value:
                filters[field] = value

    def period_fields():
        for col, field, title in zip(st.columns(2), ('date_from', 'date_to'), ('С даты', 'По дату')):
            value = col.date_input(title, value=None, format='DD.MM.YYYY', key='studio_filter_' + field)
            if value:
                filters[field] = value

    submit = False
    if advanced_fields or has_period:
        if quick:
            if toolbar.button('Все фильтры', key='studio_open_filters', icon=':material/tune:'):
                event_filter_drawer(advanced_fields, choices, display, has_period)
        else:
            with st.expander('Все фильтры'):
                select_fields(advanced_fields)
                if has_period:
                    period_fields()
                submit = st.button('Применить', key='studio_apply', width='stretch')
    if submit:
        if filters.get('date_from') and filters.get('date_to') and filters['date_from'] > filters['date_to']:
            st.error('Дата окончания периода должна быть не раньше даты начала.')
            submit = False
        else:
            st.session_state['studio_applied_filters'] = applied = filters.copy()

    conditions = []
    for field, title in [*fields, ('date_from', 'С'), ('date_to', 'По')]:
        value = applied.get(field)
        if value:
            text = value.strftime('%d.%m.%Y') if field in ('date_from', 'date_to') else display(value)
            conditions.append(f'<li>{title} · {escape(str(text))}</li>')
    if conditions:
        st.html('<ul class="workspace-active-filters" aria-label="Применённые условия">'
                + ''.join(conditions) + '</ul>')
    if applied or filters or st.session_state.get('studio_status', st.session_state.get('studio_status_value')) not in (None, 'all'):
        st.button('Сбросить фильтры', key='studio_clear_filters', on_click=reset, type='tertiary')
    return filters, submit


@st.dialog('Все фильтры', width='large')
def event_filter_drawer(fields, choices, display, has_period):
    applied = st.session_state.get('studio_applied_filters', {})
    with st.container(key='v5_filter_drawer'):
        with st.form('studio_advanced_filters', border=False):
            values = {}
            columns = st.columns(2)
            for index, (field, title) in enumerate(fields):
                options = [None, *choices[field]]
                values[field] = columns[index % 2].selectbox(
                    title, options, index=options.index(applied.get(field)) if applied.get(field) in options else 0,
                    key='studio_drawer_' + field, placeholder='Все', format_func=lambda value: display(value) if value else 'Все',
                )
            if has_period:
                for column, field, title in zip(st.columns(2), ('date_from', 'date_to'), ('С даты', 'По дату')):
                    values[field] = column.date_input(title, value=applied.get(field), format='DD.MM.YYYY')
            clear, apply = st.columns(2)
            reset_requested = clear.form_submit_button('Сбросить', width='stretch')
            submit = apply.form_submit_button('Применить', type='primary', width='stretch')
        if reset_requested:
            reset()
            st.rerun()
        if submit:
            if values.get('date_from') and values.get('date_to') and values['date_from'] > values['date_to']:
                st.error('Дата окончания периода должна быть не раньше даты начала.')
                return
            st.session_state['studio_applied_filters'] = {
                **{field: value for field, value in applied.items() if field not in values},
                **{field: value for field, value in values.items() if value},
            }
            st.rerun()


@st.dialog('Источники и подтверждающие цитаты', width='large')
def document_dialog(row):
    sources = {item['url']: item['name'] for item in row['sources'] if item.get('url')}
    quoted = set()
    for i, item in enumerate(row['evidence']):
        url = item.get('source_url')
        st.caption(EVIDENCE_LABELS.get(item.get('kind'), 'Цитата из источника'))
        st.html('<blockquote class="studio-quote">' + escape(item['quote']) + '</blockquote>')
        if url:
            source_link(sources.get(url) or 'Открыть оригинал', url, key=f'studio_quote_link_{i}')
            quoted.add(url)
    if not row['evidence']:
        st.caption('Для этого сигнала нет сохранённой цитаты.')
    for i, (url, name) in enumerate(sources.items()):
        if url not in quoted:
            source_link(name or 'Открыть оригинал', url, key=f'studio_document_link_{i}')


def assistant_dialog(row):
    if not row:
        agent_dialog()
        return
    by_url = {item["url"]: item.get("name") for item in row.get("sources", [])}
    documents = [{"url": url, "source_name": name,
                  "fragments": [p for p in row.get("evidence", []) if p.get("source_url") == url]}
                 for url, name in by_url.items()]
    agent_dialog({"company_id": row.get("inn"), "company_name": row.get("company_name"),
                  "inn": row.get("inn"), "event_id": row.get("event_id"),
                  "candidate_reference": row.get("candidate_reference"), "document_id": row.get("document_id"),
                  "source_name": row.get("candidate_source"),
                  "events": [{**row, "evidence": documents}]})


def details(row, key='studio', *, show_header=True):
    status = row['status']
    inn = row.get('inn')
    name = row.get('company_name') or 'Компания не установлена'
    evidence, sources = row['evidence'], row['sources']
    quote = evidence[0]['quote'] if evidence else ''
    reason = (row.get('reason') or '').strip()
    description = (row.get('description') or '').strip()
    if quote and description.endswith(quote):
        description = description[:-len(quote)].rstrip()

    company = f'<h3 class="event-company" id="workspace-card">{escape(name)}</h3>' if show_header else ''
    st.html(f'<span class="event-status {status}">{BADGES[status]}</span>{company}')
    meta = ['ИНН ' + (inn or 'не установлен')]
    if row.get('event_date'):
        date_title = 'Публикация' if row.get('date_kind') == 'publication' else 'Дата события'
        meta.append(f"{date_title} {format_date(row['event_date'])}")
    st.caption(' · '.join(meta))
    if inn:
        st.code(inn, language=None)

    event_type = row.get('event_type')
    if event_type:
        st.html(f'<h4 class="event-type">{escape(label(event_type))}</h4>')
    if description and description != reason:
        st.html(f'<p class="event-description">{escape(description)}</p>')
    if status == 'scenario':
        st.caption('Контрольная разметка новости' if row.get('kind') == 'news'
                   else 'Источник подтверждает публикацию вакансии. Динамику найма нужно проверить отдельно.')

    for trigger in row['triggers']:
        is_risk = trigger.get('type') == 'risk'
        if not is_risk and not evidence:
            continue
        heading = 'Риск-сигнал' if is_risk else 'Предложение приостановлено — проверка риска' if trigger.get('blocked') else 'Что обсудить с компанией'
        if situations := trigger.get('situations'):
            st.caption(' · '.join(situations))
        if category := trigger.get('category'):
            st.caption('Категория: ' + category)
        if trigger.get('priority'):
            st.caption('Приоритет: ' + {'high': 'высокий', 'medium': 'средний', 'low': 'низкий'}.get(trigger['priority'], trigger['priority']))
        product = escape(trigger.get('product') or ('Сигнал риска' if is_risk else 'Банковский продукт'))
        st.html(f'<section class="event-offer"><small>{heading}</small>'
                f'<h4>{product}</h4><p>{escape(trigger["reason"])}</p></section>')
        for check in trigger.get('checks', []):
            st.caption(check)
        for extra in trigger.get('additional', []):
            st.write(('Приостановлено: ' if extra.get('blocked') else 'Дополнительно: ') + extra['product'])
            st.caption(extra['reason'])
            for check in extra.get('checks', []):
                st.caption(check)
    if row.get('risk_review'):
        st.warning('Риск-сигналы компании: ' + '; '.join(row['risk_review']))
    if changes := row.get('attributes', {}).get('changes_pct'):
        metrics = {'revenue': 'Выручка', 'profit': 'Чистая прибыль', 'receivables': 'Дебиторская задолженность',
                   'inventory': 'Запасы', 'raw_material_cost': 'Расходы на сырьё'}
        for metric, change in changes.items():
            st.caption(f'{metrics.get(metric, metric)}: {change:+.1f}% к предыдущему сопоставимому периоду')
    if row.get('identification') == 'matched':
        st.caption('Идентификация: ИНН сверён с реестром МСП. Достоверность: подтверждающая цитата и сверка, не вероятность.')
    if evidence and any(trigger.get('type') == 'product' for trigger in row['triggers']):
        st.caption('Потребность в финансировании следует уточнить у компании.')
    if reason:
        reason_label = {'review': 'Почему нужна проверка', 'archive': 'Причина отмены'}.get(status, 'Основание')
        st.html(f'<section class="event-reason"><h4>{reason_label}</h4><p>{escape(reason)}</p></section>')
    elif not row['triggers'] and status == 'ok':
        st.caption('Банковская рекомендация не сформирована.')

    if evidence:
        source_name = next((s.get('name') for s in sources if s.get('url') == evidence[0].get('source_url')), None)
        caption = 'Цитата' + (f' · {escape(source_name)}' if source_name else ' из источника')
        st.html(f'<figure class="event-evidence"><figcaption>{caption}</figcaption>'
                f'<blockquote>{escape(quote)}</blockquote></figure>')
    else:
        st.warning('Подтверждающий фрагмент отсутствует.')
        if not sources:
            st.caption('Источник не указан.')

    with st.container(horizontal=True, gap='small', key=f'{key}_card_actions'):
        if evidence or len(sources) > 1:
            if st.button('Цитаты и источники' if evidence else 'Источники', key=f'{key}_open_source'):
                document_dialog(row)
        elif sources:
            source_link(sources[0].get('name') or 'Открыть источник', sources[0]['url'], key=f'{key}_source_0')

        lookup = status == 'ok' and inn
        if lookup or any(row.get(k) for k in ('region', 'category', 'okved')):
            registry_panel = st.popover('Сведения из реестра' if lookup else 'Сведения о компании',
                                        key=f'{key}_registry', on_change='rerun')
            if registry_panel.open:
                with registry_panel:
                    registry = {}
                    if lookup:
                        try:
                            registry = load_company(inn) or {}
                            if not registry:
                                st.caption('Компания не найдена в текущем снимке реестра.')
                        except DataUnavailable as exc:
                            st.error(str(exc))
                    facts = [('ИНН', inn), ('Регион', registry.get('region') or row.get('region')),
                             ('Категория МСП', registry.get('category') or row.get('category')),
                             ('ОКВЭД', registry.get('main_okved') or row.get('okved')),
                             ('Дата снимка', registry.get('as_of'))]
                    values = ''.join(f'<div><dt>{title}</dt><dd>{escape(str(value))}</dd></div>'
                                     for title, value in facts if value)
                    st.html(f'<dl class="event-company-facts">{values}</dl>')
        if st.button('Объяснить с ИИ', key=f'{key}_explain', type='tertiary'):
            assistant_dialog(row)
    if lookup:
        company_contacts(inn, key)


def analytics(rows):
    if not rows:
        st.info('В ленте пока нет записей. Сводка появится после загрузки первого события или результата проверки.')
        return

    metrics = [
        ('Записи в ленте', len(rows)),
        ('Подтверждённые события', sum(row['status'] == 'ok' for row in rows)),
        ('Компании с ИНН', len({row['inn'] for row in rows if row.get('inn')})),
        ('Карточки с рекомендацией', sum(any(t.get('type') != 'risk' and not p.get('blocked')
                                             for t in row['triggers'] for p in (t, *t.get('additional', [])))
                                         for row in rows)),
    ]
    with st.container(key='studio_metrics'):
        st.html('<dl class="workspace-metrics">' + ''.join(
            f'<div><dt>{title}</dt><dd><strong>{count}</strong></dd></div>'
            for title, count in metrics) + '</dl>')

    group_labels = {
        'status': 'По статусу', 'event_type': 'По типу события', 'region': 'По региону',
        'okved': 'По отрасли (ОКВЭД)', 'product': 'По банковскому продукту',
    }
    with st.container(key='studio_breakdown', border=True):
        title, control = st.columns([1.5, 1], gap='small', vertical_alignment='center')
        title.subheader('Распределение записей')
        group = control.selectbox('Группировка записей', list(group_labels),
                                  format_func=group_labels.__getitem__, key='studio_analytics_group',
                                  label_visibility='collapsed')

        counts = Counter()
        covered = 0
        for row in rows:
            if group == 'product':
                values = {p['product'] for t in row['triggers'] for p in (t, *t.get('additional', []))
                          if p.get('product') and not p.get('blocked') and t.get('type') != 'risk'}
            elif group == 'event_type':
                values = [label(row.get('event_type'))]
            elif group == 'status':
                values = [BADGES[row['status']]]
            else:
                values = [row[group]] if row.get(group) else []
            if values:
                covered += 1
                counts.update(values)

        if not counts:
            field = {'region': 'регион', 'okved': 'ОКВЭД', 'product': 'банковский продукт'}[group]
            st.info(f'В загруженных записях не указан {field}. Выберите другую группировку.')
            return

        coverage = f'Записей в расчёте — {covered} из {len(rows)}.'
        if group == 'product':
            coverage += ' Одна карточка может входить в несколько продуктов.'
        st.caption(coverage)

        bars = [
            f'<div class="studio-bar-row"><span>{escape(str(category))}</span>'
            f'<div aria-hidden="true"><i style="width:{count / covered * 100:.2f}%"></i></div>'
            f'<b>{count}</b></div>'
            for category, count in sorted(counts.items(), key=lambda item: (-item[1], str(item[0])))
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
        st.caption('Ожидаем первую загрузку документов.')
    elif not run['finished_at']:
        st.caption('Идёт обработка новых документов.')
    elif run['error']:
        st.warning(f"Обновление прервалось. Обработано документов — {run['processed']}, "
                   f"опубликовано событий — {run['published']}.")
    elif run.get('waiting_for_registry'):
        st.info('Документы в очереди. Для сверки ИНН требуется загрузить реестр МСП.')
    else:
        st.caption(f"За последнее обновление обработано документов — {run['processed']}, новых событий — {run['published']}.")


def _event_product(row):
    triggers = row.get('triggers', [])
    for trigger in triggers:
        if trigger.get('type') == 'risk':
            return trigger.get('product') or 'Проверить риски компании', 'Риск-сигнал'
    if row['status'] != 'ok' or not row.get('evidence'):
        return None, None
    for trigger in triggers:
        if trigger.get('product') and not trigger.get('blocked'):
            return trigger['product'], 'Банковский продукт'
    return None, None


def _latest(rows):
    return sorted(rows, key=lambda row: str(row.get('event_date') or ''), reverse=True)


def _event_card(row, key, *, expanded=False):
    name = row.get('company_name') or 'Компания не установлена'
    product, product_label = _event_product(row)
    date = row.get('event_date')
    with st.container(border=True, key=key + '_shell'):
        workspace_summary(name, meta=(f"ИНН {row['inn']}" if row.get('inn') else None, row.get('region'),
                                      industry_label(row.get('okved'))),
                          event=label(row.get('event_type')), description=row.get('description'),
                          status=(BADGES[row['status']], format_date(date) if date else None),
                          product=product, product_label=product_label)
        card = expandable_card('Событие и доказательства', key, expanded=expanded)
        if card.open:
            with card, st.container(key=f'v5_event_details_{key}'):
                details(row, key, show_header=expanded)
            return row
    return None


def _event_cards(rows):
    ids = [row['id'] for row in rows]
    linked = st.query_params.get('selected')
    if linked and linked not in ids:
        st.info('Карточка по ссылке отсутствует в текущей выборке. Проверьте фильтры или выберите другую запись.')
    page_size = 12
    page_key = f'v5_event_page_{hash(tuple(ids))}'
    changed = st.session_state.get('v5_event_link') != linked
    if linked in ids and (changed or page_key not in st.session_state):
        st.session_state[page_key] = ids.index(linked) // page_size + 1
        st.session_state[f'v5_event_{linked}'] = True
    st.session_state['v5_event_link'] = linked
    page = 1
    if len(rows) > page_size:
        page = st.number_input('Страница', min_value=1, max_value=(len(rows) - 1) // page_size + 1,
                               step=1, key=page_key, width=170)
    opened = []
    for row in rows[(page - 1) * page_size:page * page_size]:
        if _event_card(row, f'v5_event_{row["id"]}', expanded=row['id'] == linked):
            opened.append(row)
    return next((row for row in opened if row['id'] == linked), opened[0] if opened else None)


def _companies_view(rows, compact):
    grouped = {}
    for row in rows:
        if row.get('inn'):
            grouped.setdefault(row['inn'], []).append(row)
    st.caption(f'Компаний с ИНН {len(grouped)}')
    if not grouped:
        st.info('По этим условиям компаний нет. Измените поиск или дождитесь загрузки событий.')
        return
    entries = sorted(grouped.items(), key=lambda item: (item[1][0].get('company_name') or '').casefold())
    page_size = 12
    page = 1
    if len(entries) > page_size:
        page = st.number_input('Страница компаний', min_value=1, max_value=(len(entries) - 1) // page_size + 1,
                               step=1, key=f'v5_company_page_{hash(tuple(grouped))}', width=190)
    for inn, events in entries[(page - 1) * page_size:page * page_size]:
        row = events[0]
        with st.container(border=True):
            workspace_summary(row.get('company_name') or 'Компания не установлена',
                              meta=(f'ИНН {inn}', row.get('region'), industry_label(row.get('okved'))),
                              status=(f'Событий {len(events)}',), compact=compact)
            company = expandable_card('События компании', f'v5_company_{inn}')
            if company.open:
                with company:
                    if any(event['status'] == 'ok' for event in events):
                        company_contacts(inn, 'companies')
                    for event in events:
                        st.button(label(event.get('event_type')), key=f'company_event_{event["id"]}',
                                  on_click=_open_event, args=(event['id'],))


def _open_event(row_id):
    st.session_state.pop('studio_status', None)
    st.session_state['studio_status_value'] = 'all'
    st.query_params.update(page='feed', selected=row_id)


def studio(archive_demo, registry_search):
    if st.session_state.pop('studio_notice_event_link', False):
        reset()
    deep_link = 'selected' in st.query_params or st.query_params.get('assistant') == '1'
    page = st.query_params.get('page', 'feed' if deep_link else 'recommendations')
    if page == 'selection':
        st.query_params['page'] = page = 'feed'
    if page not in WORKSPACE_PAGES and page != 'home':
        page = 'recommendations'
    theme = 'dark' if st.query_params.get('theme') == 'dark' else 'light'
    styles = ('studio.css', 'detail.css', 'analytics.css', 'studio-controls.css', 'selectors.css')
    if page != 'home':
        styles += ('workspace-v5.css', 'notifications.css', 'assistant.css', 'assistant-data.css')
    css = '\n'.join(Path(__file__).with_name(name).read_text(encoding='utf-8') for name in styles)
    layout = ' studio-workspace' if page != 'home' else ''
    shared = ' studio-page-feed' if page not in ('home', 'feed', 'sector', 'analytics') else ''
    st.html(f'<style>{css}</style><span class="studio-theme-{theme} studio-page-{page}{shared}{layout}"></span>')
    if page == 'home':
        landing = Path(__file__).with_name('landing.html').read_text(encoding='utf-8')
        dark = theme == 'dark'
        other_theme = 'light' if dark else 'dark'
        st.html(landing.format(
            theme=theme,
            feed_url=f'?page=recommendations&amp;theme={theme}',
            theme_url=f'?page=home&amp;theme={other_theme}',
            theme_label='Включить светлую тему' if dark else 'Включить тёмную тему',
            image_suffix='-night' if dark else '',
        ))
        return
    header(page, theme)
    with st.container(key='studio_section'):
        if page not in ADMIN_PAGES:
            page_heading(page, archive_demo)
        if page in ADMIN_PAGES:
            with st.container(key='v5_admin'):
                show_admin(page)
        elif page == 'triggers':
            show_catalog(open_catalog_rule)
        elif page == 'sector':
            show_sector_radar()
        elif page == 'recommendations':
            show_recommendations(label, pipeline_summary)
        else:
            show_page(page, archive_demo)
        if page not in ADMIN_PAGES:
            with st.container(horizontal=True, key='workspace_footer'):
                with st.popover('Реестр МСП', icon=':material/search:', key='workspace_registry'):
                    registry_search()
                notification_panel()
                if page in ('recommendations', 'sector'):
                    st.button('Компании', key='workspace_companies', type='tertiary',
                              on_click=_workspace_page, args=('companies',))
                if page == 'recommendations':
                    st.button('Каталог триггеров', key='rec_catalog', type='tertiary',
                              on_click=_workspace_page, args=('triggers',))
                if page == 'sector':
                    st.button('Обновить данные', key='studio_refresh')


def show_page(page, archive_demo):
    with st.container(horizontal=True, gap='small', key='v5_workspace_links'):
        if page != 'companies':
            st.button('Компании', type='tertiary', key='studio_companies',
                      on_click=_workspace_page, args=('companies',))
        st.button('Каталог триггеров', type='tertiary', key='studio_catalog',
                  on_click=_workspace_page, args=('triggers',))
        st.button('Обновить данные', type='tertiary', key='studio_refresh')
        if page == 'feed':
            with st.popover('Статус обработки'):
                pipeline_summary()
    try:
        candidates = load_candidates()
    except DataUnavailable as exc:
        candidates = []
        st.warning(f"Часть сведений о статусах недоступна. {exc}")

    options = {}
    if page != 'analytics':
        try:
            options = load_filter_options()
            if archive_demo:
                for key, values in load_demo_observations(options=True).items():
                    options[key] = sorted(set(options.get(key, [])) | set(values))
        except DataUnavailable as exc:
            st.warning(str(exc))
    try:
        all_rows = load_rows({}, archive_demo, candidates)
    except DataUnavailable as exc:
        st.error(str(exc))
        return
    linked = st.query_params.get('selected', '')
    if page == 'feed' and re.fullmatch(r'event:[a-f0-9]{64}', linked) and not any(
        row['id'] == linked for row in all_rows
    ):
        try:
            event = load_event(linked.removeprefix('event:'))
        except DataUnavailable as exc:
            st.warning(str(exc))
        else:
            if event:
                all_rows.extend(event_rows([event], [], []))
    if page == 'analytics':
        analytics(all_rows)
        if st.query_params.get('assistant') == '1':
            assistant_dialog(all_rows[0] if all_rows else None)
        return

    options['sources'] = sorted({s['name'] for row in all_rows for s in row['sources'] if s.get('name')})
    with st.container(key='studio_feed', border=True):
        tabs = st.container() if page == 'feed' else None
        toolbar = st.container(horizontal=True, gap='small', key='workspace_toolbar')
        filter_panel(options, quick=True, toolbar=toolbar)
        applied = st.session_state.get('studio_applied_filters')
        try:
            rows = load_rows(applied, archive_demo, candidates) if applied else all_rows
        except DataUnavailable as exc:
            st.error(str(exc))
            return
        with toolbar:
            if page == 'feed':
                sort = st.selectbox('Сортировка', ['По дате события', 'По названию компании'],
                                    key='studio_sort', label_visibility='collapsed')
            compact = view_mode('studio_view_mode') == 'Компактный список'
        rows = _latest(rows)
        if page == 'companies':
            _companies_view(rows, compact)
            return
        if sort == 'По названию компании':
            rows = sorted(rows, key=lambda row: (row.get('company_name') or '').casefold())
        statuses = [s for s in STATUSES if archive_demo or s != 'scenario']
        counts = Counter(row['status'] for row in rows)
        counts['all'] = len(rows)
        saved_status = st.session_state.get('studio_status_value', 'all')
        status = tabs.pills('Статус', statuses, key='studio_status', required=True, wrap=False,
                            label_visibility='collapsed',
                          default=saved_status if saved_status in statuses else 'all',
                          format_func=lambda value: f'{STATUSES[value]} · {counts[value]}')
        st.session_state['studio_status_value'] = status
        visible = rows if status == 'all' else [r for r in rows if r['status'] == status]
        if visible:
            st.caption(f'Событий {len(visible)}')
            if compact:
                with st.container(key='studio_event_list'):
                    selected = event_picker(visible)
                if selected:
                    with st.container(key='studio_card'):
                        details(selected)
            else:
                selected = _event_cards(visible)
            with st.expander('Выгрузка'):
                st.download_button('Скачать CSV', data=csv_bytes(visible), file_name='factscope.csv', mime='text/csv')
        else:
            if linked and not applied and status == 'all':
                st.info('Карточка по ссылке больше недоступна в ленте.')
            else:
                st.info('Подходящих событий нет. Измените условия поиска.' if applied or status != 'all'
                        else 'Событий пока нет. Они появятся после обработки документов.')
            selected = None

    if st.query_params.get('assistant') == '1':
        assistant_dialog(selected)
