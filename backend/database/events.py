from psycopg.types.json import Jsonb

from backend.repositories.registry import engine


def list_events():
    with engine.begin() as connection:
        rows = connection.exec_driver_sql(
            "SELECT payload FROM events ORDER BY created_at DESC, event_id"
        ).fetchall()
    return [row[0] for row in rows]


def list_candidates():
    with engine.begin() as conn:
        rows = conn.exec_driver_sql(
            """SELECT c.document_id, c.document->'source', c.candidate, c.outcome,
                      n.payload->>'reason'
               FROM candidate_results c
               LEFT JOIN notifications n ON n.kind = 'winner_conflict'
                 AND c.candidate->>'status' = 'verified'
                 AND c.outcome <> 'stale'
                 AND n.event_id = encode(sha256(convert_to(c.candidate->>'event_key', 'UTF8')), 'hex')
                 AND n.revision = (c.candidate->>'revision')::bigint
               ORDER BY c.processed_at DESC, c.source_name, c.document_id"""
        ).fetchall()
    return [dict(document_id=d, source=s,
                 candidate={**c, "reason": reason} if reason else c,
                 outcome="winner_conflict" if reason else o)
            for d, s, c, o, reason in rows]


def list_notifications(after):
    with engine.begin() as conn:
        rows = conn.exec_driver_sql(
            "SELECT id, event_id, revision, kind, payload FROM notifications "
            "WHERE id > %s ORDER BY id LIMIT 100", (after,)
        ).fetchall()
    return [dict(id=i, event_id=e, revision=r, kind=k, payload=p) for i, e, r, k, p in rows]


def active_cancellation_target(purchase_number, published_at):
    with engine.connect() as conn:
        rows = conn.exec_driver_sql(
            """SELECT DISTINCT ce.event_key, r.payload#>>'{metadata,protocol,protocol_number}', es.revision
               FROM events e
               JOIN event_state es USING(event_id)
               JOIN event_sources s USING(event_id)
               JOIN raw_records r ON r.id=s.raw_record_id
               JOIN company_events ce ON ce.raw_record_id=r.id AND ce.revision=es.revision
               WHERE starts_with(ce.event_key, %s)
                 AND e.payload->>'event_type' = 'construction_tender_won'
                 AND ce.status = 'verified' AND NOT es.winner_conflict
                 AND r.payload#>>'{metadata,protocol,purchase_number}'=%s
                 AND r.payload#>>'{metadata,protocol,kind}'='final'
                 AND r.payload#>>'{metadata,protocol,representation}' IN ('pdf', 'docx')
                 AND NULLIF(r.payload#>>'{metadata,protocol,protocol_number}', '') IS NOT NULL
                 AND (r.payload->>'published_at')::timestamptz < %s
               LIMIT 2""",
            (f"eis:{purchase_number}:", purchase_number, published_at),
        ).fetchall()
    if len(rows) == 1:
        event_key, protocol_number, revision = rows[0]
        return event_key.split(":", 2)[2], protocol_number, revision
    return None


def _current_publication_proof(conn, event_id, source):
    return conn.exec_driver_sql(
        """SELECT
            (SELECT s.evidence FROM event_sources s
                JOIN raw_records r ON r.id=s.raw_record_id
                JOIN company_events ce USING(raw_record_id)
                WHERE s.event_id=%s AND r.source=%s AND r.payload->>'source_url'=%s
                ORDER BY ce.revision DESC, ce.id LIMIT 1),
            (SELECT ce.candidate->>'event_date' FROM event_sources s
                JOIN company_events ce USING(raw_record_id)
                WHERE s.event_id=%s AND ce.candidate->>'event_date' IS NOT NULL
                ORDER BY ce.revision DESC, ce.id LIMIT 1)""",
        (event_id, source["name"], source["url"], event_id),
    ).one()


def apply_revision(conn, candidate, event, raw_record_id=None):
    from backend.pipeline import event_id_for

    event_id = event_id_for(candidate.event_key)
    conn.exec_driver_sql("INSERT INTO event_state (event_id) VALUES (%s) ON CONFLICT DO NOTHING", (event_id,))
    revision, winner, disputed = conn.exec_driver_sql(
        "SELECT revision, winner_inn, winner_conflict FROM event_state WHERE event_id=%s FOR UPDATE",
        (event_id,),
    ).one()
    if candidate.revision < revision:
        return "stale"
    inn = candidate.inn if candidate.status == "verified" else None
    if candidate.revision == revision:
        if disputed:
            return "winner_conflict"
        if not (inn and winner and inn != winner):
            return "already_processed"
        conn.exec_driver_sql("UPDATE event_state SET winner_inn=NULL, winner_conflict=true WHERE event_id=%s",
                             (event_id,))
        # event_sources and product triggers reference the card with ON DELETE CASCADE.
        conn.exec_driver_sql("DELETE FROM events WHERE event_id=%s", (event_id,))
        notify(conn, event_id, revision, "winner_conflict", {
            "reason": "Документы одной ревизии указывают разные ИНН победителя. Рекомендация снята.",
            "inns": sorted((inn, winner)),
        })
        return "winner_conflict"

    conn.exec_driver_sql("UPDATE event_state SET revision=%s, winner_inn=%s, winner_conflict=false "
                         "WHERE event_id=%s", (candidate.revision, inn, event_id))
    previous = conn.exec_driver_sql("SELECT payload FROM events WHERE event_id=%s", (event_id,)).fetchone()
    if event:
        payload = event.model_dump(mode="json")
        notice_date = candidate.event_date.isoformat() if candidate.event_date else None
        source = payload["sources"][0]
        if previous and previous[0] == payload:
            if raw_record_id is None:
                return "unchanged"
            previous_quote, previous_date = _current_publication_proof(conn, event_id, source)
            notice_date = notice_date or previous_date
            if previous_quote == candidate.evidence and previous_date == notice_date:
                return "unchanged"
        else:
            conn.exec_driver_sql("DELETE FROM event_sources WHERE event_id=%s", (event_id,))
            conn.exec_driver_sql("INSERT INTO events (event_id,payload) VALUES (%s,%s) "
                         "ON CONFLICT (event_id) DO UPDATE SET payload=EXCLUDED.payload",
                         (event_id, Jsonb(payload)))
            conn.exec_driver_sql("DELETE FROM triggers WHERE event_id=%s", (event_id,))
            conn.exec_driver_sql("INSERT INTO triggers(event_id,rule_id,payload) VALUES (%s,%s,%s)",
                                 [(event_id, t["rule_id"], Jsonb(t)) for t in payload["triggers"]])
        kind = "updated" if previous else "published"
        payload.update(event_date=notice_date, evidence=[{"source_url": source["url"], "quote": candidate.evidence}])
    else:
        conn.exec_driver_sql("DELETE FROM events WHERE event_id=%s", (event_id,))
        kind = "cancelled" if candidate.status == "cancelled" else "no_matching_rule"
        if not previous:
            return kind
        payload = {"reason": candidate.reason}

    notify(conn, event_id, candidate.revision, kind, payload)
    return kind


def notify(conn, event_id, revision, kind, payload):
    # Serialize ID allocation through commit so a polling cursor cannot skip a late commit.
    conn.exec_driver_sql("LOCK TABLE notifications IN SHARE ROW EXCLUSIVE MODE")
    notification_id, = conn.exec_driver_sql(
        "INSERT INTO notifications(event_id,revision,kind,payload) VALUES (%s,%s,%s,%s) RETURNING id",
        (event_id, revision, kind, Jsonb(payload))
    ).fetchone()
    conn.exec_driver_sql("SELECT pg_notify('obsidian_events', %s)", (str(notification_id),))


def save_result(document, candidate, event, raw_record_id=None, detail=None):
    with engine.begin() as conn:
        if raw_record_id is not None:
            processed, = conn.exec_driver_sql(
                "SELECT processed_at FROM raw_records WHERE id=%s FOR UPDATE", (raw_record_id,)
            ).one()
            if processed:
                return 0
        outcome = "unverified"
        if candidate.status != "unverified":
            outcome = apply_revision(conn, candidate, event, raw_record_id)
        conn.exec_driver_sql(
            """INSERT INTO candidate_results(source_name,document_id,document,candidate,outcome,document_digest)
               SELECT %s, %s, doc, %s, %s, sha256(convert_to(doc::text, 'UTF8'))
               FROM (VALUES (%s::jsonb)) AS input(doc)
               ON CONFLICT (source_name,document_id,document_digest) DO UPDATE
               SET candidate=EXCLUDED.candidate, outcome=EXCLUDED.outcome, processed_at=now()""",
            (document.source.name, document.document_id, Jsonb(candidate.model_dump(mode="json")),
             outcome, Jsonb(document.model_dump(mode="json")))
        )
        if raw_record_id is not None:
            conn.exec_driver_sql(
                "INSERT INTO company_events(raw_record_id,event_key,revision,status,candidate,outcome) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (raw_record_id, candidate.event_key, candidate.revision, candidate.status,
                 Jsonb(detail or candidate.model_dump(mode="json")), outcome))
            if event and outcome in {"published", "updated", "unchanged", "already_processed"}:
                conn.exec_driver_sql(
                    "INSERT INTO event_sources SELECT event_id,%s,%s FROM events WHERE event_id=%s "
                    "AND payload->>'inn'=%s AND payload->>'event_type'=%s ON CONFLICT DO NOTHING",
                    (raw_record_id, candidate.evidence, event.event_id, event.inn, event.event_type))
            conn.exec_driver_sql("UPDATE raw_records SET processed_at=now() WHERE id=%s", (raw_record_id,))
    return int(outcome == "published")
