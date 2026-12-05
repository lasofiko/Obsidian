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

from frontend.config import EVIDENCE_LABELS
from frontend.data_provider import (DataUnavailable, load_candidates, load_company, load_pipeline_status,
                                    load_demo_observations, load_events, load_filter_options)
from frontend.notifications import notification_panel
from frontend.sector_radar import show_sector_radar
from frontend.selection_results import selection_results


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
          'procurement_activity': 'Участие в закупке'}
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
        fingerprint = sha256(json.dumps(key, ensure_ascii=False).encode('utf-8')).hexdigest()
        rows.append({**info, 'id': f'candidate:{fingerprint}', 'status': status,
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
        if key.startswith(('studio_filter_', 'studio_events_', 'studio_event_page_')) or key in {
            'studio_applied_filters', 'studio_status', 'studio_status_value', 'studio_selected',
        }:
            st.session_state.pop(key, None)


def apply_search():
    applied = dict(st.session_state.get('studio_applied_filters', {}))
    search = st.session_state['studio_filter_search'].strip()
    if search:
        applied['search'] = search
    else:
        applied.pop('search', None)
    st.session_state['studio_applied_filters'] = applied


def filter_panel(options, page='feed'):
    applied = st.session_state.get('studio_applied_filters', {})
    # Streamlit discards a widget's value on a page where the widget is absent.
    for field, value in applied.items():
        st.session_state.setdefault('studio_filter_' + field, value)

    search = st.text_input('Поиск по компании или ИНН', key='studio_filter_search',
                           placeholder='Название компании или ИНН', label_visibility='collapsed',
                           max_chars=200, on_change=apply_search).strip()
    filters = {'search': search} if search else {}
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

    selection = page == 'selection'
    primary = {'event_type', 'region'} if selection else set()
    select_fields([(k, t) for k, t in fields if k in primary])
    extra = [(k, t) for k, t in fields if k not in primary]
    submit = False
    if extra or has_period:
        with st.expander('Ещё фильтры' if selection else 'Фильтры'):
            select_fields(extra)
            if has_period:
                period_fields()
            if not selection:
                submit = st.button('Применить', key='studio_apply', width='stretch')
    if selection and (fields or has_period):
        submit = st.button('Показать результаты', key='studio_apply', type='primary')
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


@st.dialog('Источники и подтверждающие цитаты', width='large')
def document_dialog(row):
    sources = {item['url']: item['name'] for item in row['sources'] if item.get('url')}
    quoted = set()
    for i, item in enumerate(row['evidence']):
        url = item.get('source_url')
        st.caption(EVIDENCE_LABELS.get(item.get('kind'), 'Цитата из источника'))
        st.html('<blockquote class="studio-quote">' + escape(item['quote']) + '</blockquote>')
        if url:
            st.link_button(sources.get(url) or 'Открыть оригинал', url, key=f'studio_quote_link_{i}')
            quoted.add(url)
    if not row['evidence']:
        st.caption('Для этого сигнала нет сохранённой цитаты.')
    for i, (url, name) in enumerate(sources.items()):
        if url not in quoted:
            st.link_button(name or 'Открыть оригинал', url, key=f'studio_document_link_{i}')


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
    inn = row.get('inn')
    name = row.get('company_name') or 'Компания не установлена'
    evidence, sources = row['evidence'], row['sources']
    quote = evidence[0]['quote'] if evidence else ''
    reason = (row.get('reason') or '').strip()
    description = (row.get('description') or '').strip()
    if quote and description.endswith(quote):
        description = description[:-len(quote)].rstrip()

    st.html(f'<span class="event-status {status}">{BADGES[status]}</span>'
            f'<h3 class="event-company" id="workspace-card">{escape(name)}</h3>')
    meta = ['ИНН ' + (inn or 'не установлен')]
    if row.get('event_date'):
        date_title = 'Публикация' if row.get('date_kind') == 'publication' else 'Дата события'
        meta.append(f"{date_title} {row['event_date']}")
    st.caption(' · '.join(meta))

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
    if any(trigger.get('type') == 'product' for trigger in row['triggers']):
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
    elif not sources:
        st.caption('Источник не указан.')

    with st.container(horizontal=True, gap='small', key='studio_card_actions'):
        if evidence or len(sources) > 1:
            if st.button('Цитаты и источники' if evidence else 'Источники', key='studio_open_source'):
                document_dialog(row)
        elif sources:
            st.link_button(sources[0].get('name') or 'Открыть источник', sources[0]['url'],
                           key='studio_source_0')

        lookup = status == 'ok' and inn
        if lookup or any(row.get(k) for k in ('region', 'category', 'okved')):
            registry_panel = st.popover('Сведения из реестра' if lookup else 'Сведения о компании',
                                        key='studio_registry', on_change='rerun')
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
        if st.button('Объяснить карточку', key='studio_explain', type='tertiary'):
            assistant_dialog(row)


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


def studio(archive_demo, registry_search):
    deep_link = 'selected' in st.query_params or st.query_params.get('assistant') == '1'
    page = st.query_params.get('page', 'feed' if deep_link else 'home')
    if page not in PAGES:
        page = 'home'
    theme = 'dark' if st.query_params.get('theme') == 'dark' else 'light'
    css = '\n'.join(Path(__file__).with_name(name).read_text(encoding='utf-8')
                    for name in ('studio.css', 'detail.css', 'analytics.css', 'selection.css', 'selectors.css'))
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
    if page == 'selection':
        mode = st.segmented_control('Источник выборки', ['События', 'Реестр МСП'], default='События',
                                    required=True, key='studio_selection_mode', label_visibility='collapsed')
        if mode == 'Реестр МСП':
            registry_search()
            return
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
    if page == 'analytics':
        analytics(all_rows)
        if st.query_params.get('assistant') == '1':
            assistant_dialog(all_rows[0] if all_rows else None)
        return

    options['sources'] = sorted({s['name'] for row in all_rows for s in row['sources'] if s.get('name')})
    left, right = st.columns([1, 1.8], gap='large')
    with left.container(key='studio_feed'):
        filter_panel(options, page)
        applied = st.session_state.get('studio_applied_filters')
        try:
            rows = load_rows(applied, archive_demo, candidates) if applied else all_rows
        except DataUnavailable as exc:
            st.error(str(exc))
            return
        statuses = [s for s in STATUSES if archive_demo or s != 'scenario']
        counts = Counter(row['status'] for row in rows)
        counts['all'] = len(rows)
        saved_status = st.session_state.get('studio_status_value', 'all')
        status = st.pills('Статус', statuses, key='studio_status', required=True, wrap=True,
                          default=saved_status if saved_status in statuses else 'all',
                          format_func=lambda value: f'{STATUSES[value]} · {counts[value]}')
        st.session_state['studio_status_value'] = status
        visible = rows if status == 'all' else [r for r in rows if r['status'] == status]
        if page == 'feed':
            if visible:
                jump = st.empty()
                with st.container(key='studio_event_list'):
                    selected = event_picker(visible)
                if selected:
                    jump.html('<a class="workspace-card-jump" href="#workspace-card" target="_self">К выбранной карточке ↓</a>')
                st.download_button('Скачать CSV', data=csv_bytes(visible), file_name='factscope.csv', mime='text/csv')
            else:
                st.info('Подходящих событий нет. Измените условия поиска.' if applied or status != 'all'
                        else 'Событий пока нет. Они появятся после обработки документов.')
                selected = None

    with right:
        if page == 'selection':
            selected = selection_results(visible, csv_export=csv_bytes, event_label=label, status_labels=BADGES)
        if selected:
            with st.container(key='studio_detail'):
                if st.session_state.get('studio_last_card') != selected['id']:
                    st.session_state['studio_last_card'] = selected['id']
                    st.session_state['studio_card_motion'] = not st.session_state.get('studio_card_motion', False)
                with st.container(key='studio_card'):
                    if st.session_state.get('studio_card_motion'):
                        st.html('<span class="studio-card-alternate"></span>')
                    details(selected)
    if st.query_params.get('assistant') == '1':
        assistant_dialog(selected)
