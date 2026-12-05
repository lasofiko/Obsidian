"""Server-side selection over published events and the current SME registry."""
from sqlalchemy import String, bindparam, text

from backend.repositories.registry import engine


def select_events(search=None, event_type=None, region=None, category=None, okved=None,
                  rule_id=None, product=None, date_from=None, date_to=None):
    params = dict(search=search, event_type=event_type, region=region, category=category,
                  okved=okved, rule_id=rule_id, product=product,
                  date_from=date_from.isoformat() if date_from else None,
                  date_to=date_to.isoformat() if date_to else None)
    query = text("""
        SELECT * FROM (SELECT e.payload, COALESCE(c.payload, '{}'::jsonb) AS company, e.created_at, e.event_id,
            COALESCE(linked.evidence, '[]'::jsonb) AS evidence,
            COALESCE(linked.sources, '[]'::jsonb) AS sources,
            (SELECT ce.candidate->>'event_date' FROM event_sources s
                JOIN company_events ce USING(raw_record_id)
                WHERE s.event_id=e.event_id AND ce.candidate->>'event_date' IS NOT NULL
                ORDER BY ce.revision DESC, ce.id LIMIT 1) AS event_date
        FROM events e
        LEFT JOIN companies c ON c.inn=e.payload->>'inn'
        LEFT JOIN LATERAL (
            SELECT jsonb_agg(CASE WHEN jsonb_array_length(latest.evidence_items) > 0
                    THEN latest.evidence_items
                    ELSE jsonb_build_array(jsonb_build_object('quote', latest.evidence, 'source_url', latest.url))
                END ORDER BY latest.raw_record_id) AS evidence,
                jsonb_agg(jsonb_build_object('name', latest.source,
                'url', latest.url) ORDER BY latest.raw_record_id) AS sources
            FROM (
                SELECT DISTINCT ON (r.source, r.payload->>'source_url')
                    r.source, r.payload->>'source_url' AS url, s.evidence, s.raw_record_id,
                    ce.candidate->'evidence_items' AS evidence_items
                FROM event_sources s
                JOIN raw_records r ON r.id=s.raw_record_id
                LEFT JOIN company_events ce USING(raw_record_id)
                WHERE s.event_id=e.event_id
                ORDER BY r.source, r.payload->>'source_url',
                         ce.revision DESC NULLS LAST, ce.id NULLS LAST, s.raw_record_id
            ) latest
        ) linked ON TRUE
        WHERE (CAST(:search AS text) IS NULL OR strpos(lower(COALESCE(c.payload->>'name',
                                                       e.payload->>'company_name')), lower(:search)) > 0
                               OR strpos(e.payload->>'inn', :search) > 0)
          AND (CAST(:event_type AS text) IS NULL OR e.payload->>'event_type'=:event_type)
          AND (CAST(:region AS text) IS NULL OR c.region=:region)
          AND (CAST(:category AS text) IS NULL OR c.payload->>'category'=:category)
          AND (CAST(:okved AS text) IS NULL OR EXISTS (SELECT 1 FROM company_okveds o WHERE o.inn=c.inn AND o.okved=:okved))
          AND EXISTS (SELECT 1 FROM triggers t WHERE t.event_id=e.event_id
              AND (CAST(:rule_id AS text) IS NULL OR t.rule_id=:rule_id)
              AND (CAST(:product AS text) IS NULL OR t.payload->>'product'=:product))
        ) selected
        WHERE (CAST(:date_from AS text) IS NULL OR event_date >= :date_from)
          AND (CAST(:date_to AS text) IS NULL OR event_date <= :date_to)
        ORDER BY created_at DESC,event_id
    """)
    # Explicit types are required by PostgreSQL for nullable bind parameters.
    query = query.bindparams(*(bindparam(k, type_=String) for k in params))
    with engine.connect() as conn:
        rows = conn.execute(query, params).mappings().all()
    selection = []
    for row in rows:
        event = row['payload']
        sources = list(event['sources'])
        for source in row['sources']:
            if source not in sources:
                sources.append(source)
        triggers = [t for t in event['triggers']
                    if (not rule_id or t['rule_id'] == rule_id) and (not product or t.get('product') == product)]
        evidence = [item for source_evidence in row['evidence'] for item in source_evidence]
        selection.append({**event, 'sources': sources, 'triggers': triggers, 'region': row['company'].get('region'),
                          'category': row['company'].get('category'), 'okved': row['company'].get('main_okved'),
                          'event_date': row['event_date'], 'evidence': evidence})
    return selection


def filter_options():
    with engine.connect() as conn:
        return dict(conn.execute(text("""
            WITH matched AS (SELECT e.event_id,e.payload,c.inn,c.region,c.payload AS company,
                (SELECT ce.candidate->>'event_date' FROM event_sources s
                    JOIN company_events ce USING(raw_record_id)
                    WHERE s.event_id=e.event_id AND ce.candidate->>'event_date' IS NOT NULL
                    ORDER BY ce.revision DESC, ce.id LIMIT 1) AS event_date
                FROM events e LEFT JOIN companies c ON c.inn=e.payload->>'inn')
            SELECT ARRAY(SELECT DISTINCT region FROM matched WHERE region IS NOT NULL ORDER BY region) AS regions,
                ARRAY(SELECT DISTINCT company->>'category' FROM matched WHERE company->>'category' IS NOT NULL ORDER BY 1) AS categories,
                ARRAY(SELECT DISTINCT o.okved FROM matched c JOIN company_okveds o USING(inn) ORDER BY 1) AS okveds,
                ARRAY(SELECT DISTINCT payload->>'event_type' FROM matched ORDER BY 1) AS event_types,
                ARRAY(SELECT DISTINCT t.rule_id FROM matched c JOIN triggers t USING(event_id) ORDER BY 1) AS rule_ids,
                ARRAY(SELECT DISTINCT t.payload->>'product' FROM matched c JOIN triggers t USING(event_id)
                      WHERE t.payload->>'product' IS NOT NULL ORDER BY 1) AS products,
                ARRAY(SELECT DISTINCT event_date FROM matched WHERE event_date IS NOT NULL ORDER BY 1) AS event_dates
        """)).mappings().one())
