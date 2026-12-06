"""Normalize archived observations for the same selection as banking signals."""
from datetime import date


def observations(rows):
    for row in rows:
        doc = row['payload']['document']
        common = {'source': doc['source'], 'document_id': doc['document_id']}
        if row['kind'] == 'news':
            for index, event in enumerate(row['payload']['result']['events']):
                yield {**common, **event, 'id': f"{doc['document_id']}:{index}",
                       'kind': 'news', 'date_kind': 'event', 'verification': 'control_annotation'}
        else:
            fields = dict(line.split(': ', 1) for line in doc['text'].splitlines() if ': ' in line)
            yield {**common, 'id': doc['document_id'], 'kind': 'vacancy',
                   'event_type': 'vacancy_published', 'company_name': fields.get('Работодатель'),
                   'inn': fields.get('ИНН работодателя'), 'region': fields.get('Регион'),
                   'event_date': fields.get('Дата публикации'), 'date_kind': 'publication',
                   'description': fields.get('Вакансия') or doc['text'], 'evidence': doc['text'],
                   'stage': 'published', 'verification': 'source_observation'}


def select_observations(rows, *, search=None, event_type=None, region=None, category=None,
                        okved=None, rule_id=None, product=None, date_from=None, date_to=None):
    # Unverified observations have no confirmed registry category or bank recommendations.
    if any((category, okved, rule_id, product)):
        return []
    query = (search or '').strip().casefold()
    result = []
    for item in observations(rows):
        if query and not any(query in (item.get(k) or '').casefold() for k in ('company_name', 'inn', 'industry')):
            continue
        if event_type and item['event_type'] != event_type or region and item.get('region') != region:
            continue
        if date_from or date_to:
            if not item.get('event_date'):
                continue
            day = date.fromisoformat(item['event_date'])
            if date_from and day < date_from or date_to and day > date_to:
                continue
        result.append(item)
    return result


def observation_options(rows):
    items = list(observations(rows))
    return {key: sorted({item[field] for item in items if item.get(field)})
            for key, field in [('event_types', 'event_type'), ('regions', 'region'), ('event_dates', 'event_date')]}
