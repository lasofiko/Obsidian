import re

from psycopg.types.json import Jsonb

from backend.repositories.documents import mark_processed as finish_queue_record, owns_claim
from backend.repositories.registry import engine

_COURT_KEY = re.compile(
    r"court:(А[0-9]{1,3}-[0-9]+)/((?:20)?[0-9]{2})(?:-[0-9]+){0,4}:"
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}):([0-9]{10}|[0-9]{12})"
)


def list_events():
    from backend.repositories.risk_context import enrich_events

    with engine.begin() as connection:
        rows = connection.exec_driver_sql(
            "SELECT payload FROM visible_events ORDER BY created_at DESC, event_id"
        ).fetchall()
        return enrich_events(connection, [row[0] for row in rows])


def list_candidates(*, reference=None, document_id=None, source_name=None):
    targeted = reference is not None
    body = "c.document->>'text'" if targeted else "NULL"
    where = ("WHERE c.source_name=%s AND c.document_id=%s AND c.document_digest=decode(%s, 'hex')"
             if targeted else "")
    parameters = (source_name, document_id, reference) if targeted else ()
    with engine.begin() as conn:
        rows = conn.exec_driver_sql(
            f"""SELECT c.document_id, c.document->'source', c.candidate, c.outcome,
                       n.payload->>'reason', encode(c.document_digest, 'hex'), {body}
               FROM candidate_results c
               LEFT JOIN notifications n ON n.kind = 'winner_conflict'
                 AND c.candidate->>'status' = 'verified'
                 AND c.outcome <> 'stale'
                 AND n.event_id = encode(sha256(convert_to(c.candidate->>'event_key', 'UTF8')), 'hex')
                 AND n.revision = (c.candidate->>'revision')::bigint
               {where}
               ORDER BY c.processed_at DESC, c.source_name, c.document_id""",
            parameters,
        ).fetchall()
    return [dict(document_id=d, source=s,
                 candidate={**c, "reason": reason} if reason else c,
                 outcome="winner_conflict" if reason else o, reference=token,
                 **({"document_text": content} if targeted else {}))
            for d, s, c, o, reason, token, content in rows]


def list_notifications(after):
    from backend.repositories.risk_context import enrich_events

    with engine.begin() as conn:
        rows = conn.exec_driver_sql(
            "SELECT id, event_id, revision, kind, payload FROM notifications "
            "WHERE id > %s ORDER BY id LIMIT 100", (after,)
        ).fetchall()
        snapshots = [p for _, _, _, _, p in rows if p.get("inn") and p.get("triggers")]
        enriched = iter(enrich_events(conn, snapshots))
        return [dict(id=i, event_id=e, revision=r, kind=k,
                     payload=next(enriched) if p.get("inn") and p.get("triggers") else p)
                for i, e, r, k, p in rows]


def active_cancellation_targets(purchase_number, published_at):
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
                 AND (r.payload->>'published_at')::timestamptz < %s""",
            (f"eis:{purchase_number}:", purchase_number, published_at),
        ).fetchall()
    return [(event_key.split(":", 2)[2], protocol_number, revision)
            for event_key, protocol_number, revision in rows]


def _current_publication_proof(conn, event_id, source):
    return conn.exec_driver_sql(
        """SELECT
            (SELECT CASE WHEN jsonb_array_length(ce.candidate->'evidence_items') > 0
                         THEN ce.candidate->'evidence_items'
                         ELSE jsonb_build_array(jsonb_build_object('source_url', %s::text, 'quote', s.evidence))
                    END FROM event_sources s
                JOIN raw_records r ON r.id=s.raw_record_id
                JOIN company_events ce USING(raw_record_id)
                WHERE s.event_id=%s AND r.source=%s AND r.payload->>'source_url'=%s
                ORDER BY ce.revision DESC, ce.id LIMIT 1),
            (SELECT ce.candidate->>'event_date' FROM event_sources s
                JOIN company_events ce USING(raw_record_id)
                WHERE s.event_id=%s AND ce.candidate->>'event_date' IS NOT NULL
                ORDER BY ce.revision DESC, ce.id LIMIT 1)""",
        (source["url"], event_id, source["name"], source["url"], event_id),
    ).one()


def apply_revision(conn, candidate, event, raw_record_id=None, *, moderated=False):
    from backend.pipeline import event_id_for

    event_id = event_id_for(candidate.event_key)
    conn.exec_driver_sql("INSERT INTO event_state (event_id) VALUES (%s) ON CONFLICT DO NOTHING", (event_id,))
    revision, winner, disputed, resolved = conn.exec_driver_sql(
        "SELECT revision, winner_inn, winner_conflict, manually_resolved "
        "FROM event_state WHERE event_id=%s FOR UPDATE",
        (event_id,),
    ).one()
    if candidate.revision < revision:
        return "stale"
    inn = candidate.inn if candidate.status == "verified" else None
    if candidate.revision == revision and not moderated:
        if resolved:
            return "already_processed" if inn and winner == inn else "stale"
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

    conn.exec_driver_sql("UPDATE event_state SET revision=%s, winner_inn=%s, winner_conflict=false, "
                         "manually_resolved=%s WHERE event_id=%s", (candidate.revision, inn, moderated, event_id))
    previous = conn.exec_driver_sql("SELECT payload FROM events WHERE event_id=%s", (event_id,)).fetchone()
    if event:
        payload = event.model_dump(mode="json")
        notice_date = candidate.event_date.isoformat() if candidate.event_date else None
        source = payload["sources"][0]
        evidence = candidate.publication_evidence(source["url"])
        if previous and previous[0] == payload and not moderated:
            if raw_record_id is None:
                return "unchanged"
            previous_evidence, previous_date = _current_publication_proof(conn, event_id, source)
            notice_date = notice_date or previous_date
            if previous_evidence == evidence and previous_date == notice_date:
                return "unchanged"
        else:
            conn.exec_driver_sql("DELETE FROM event_sources WHERE event_id=%s", (event_id,))
            conn.exec_driver_sql("INSERT INTO events (event_id,payload) VALUES (%s,%s) "
                         "ON CONFLICT (event_id) DO UPDATE SET payload=EXCLUDED.payload",
                         (event_id, Jsonb(payload)))
            conn.exec_driver_sql("DELETE FROM triggers WHERE event_id=%s", (event_id,))
            conn.exec_driver_sql("INSERT INTO triggers(event_id,rule_id,payload) VALUES (%s,%s,%s)",
                                 [(event_id, t["rule_id"], Jsonb(t)) for t in payload["triggers"]])
        kind = "review_published" if moderated else "updated" if previous else "published"
        payload.update(event_date=notice_date, evidence=evidence)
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
        if raw_record_id is not None and _processed_at(conn, raw_record_id):
            return 0
        return _save_locked_result(conn, document, candidate, event, raw_record_id, detail)


def save_queue_result(document, candidate, event, raw_record_id, detail, cancellations, *, run_id, hold_source_reason=None):
    with engine.begin() as conn:
        if not owns_claim(conn, raw_record_id, run_id):
            return 0, 0
        if hold_source_reason is not None:
            conn.exec_driver_sql("UPDATE sector_programs SET reason=%s WHERE source_url=%s AND reason IS NULL",
                                 (hold_source_reason, str(document.source.url)))
        processed = 1
        if cancellations:
            processed += _save_prior_cancellations(conn, candidate, cancellations)
        return _save_locked_result(conn, document, candidate, event, raw_record_id, detail), processed


def _processed_at(conn, raw_record_id):
    return conn.exec_driver_sql(
        "SELECT processed_at FROM raw_records WHERE id=%s FOR UPDATE", (raw_record_id,)
    ).scalar_one()


def _save_prior_cancellations(conn, final, cancellations):
    from backend.pipeline import event_id_for

    event_id = event_id_for(final.event_key)
    conn.exec_driver_sql("INSERT INTO event_state (event_id) VALUES (%s) ON CONFLICT DO NOTHING", (event_id,))
    revision = conn.exec_driver_sql(
        "SELECT revision FROM event_state WHERE event_id=%s FOR UPDATE", (event_id,)
    ).scalar_one()
    if final.revision <= revision:
        return 0

    processed = 0
    for raw_id, document, cancellation in cancellations:
        was_processed = _processed_at(conn, raw_id) is not None
        if was_processed and conn.exec_driver_sql(
            "SELECT status FROM company_events WHERE raw_record_id=%s", (raw_id,)
        ).scalar_one_or_none() != "unverified":
            continue
        # Record the higher revision before the final can create a card or notification.
        _save_locked_result(conn, document, cancellation, None, raw_id, None)
        processed += not was_processed
    return processed


def _stored_court_key(conn, event_key):
    match = _COURT_KEY.fullmatch(event_key)
    if not match:
        return event_key
    case_number, year, decision_date, inn = match.groups()
    year = year[-2:]
    canonical = f"court:{case_number}/20{year}:{decision_date}:{inn}"
    equivalent = rf"^court:{case_number}/(20)?{year}(-[0-9]+){{0,4}}:{decision_date}:{inn}$"
    # Serialize the first write across aliases, including the legacy worker entry point.
    conn.exec_driver_sql("SELECT pg_advisory_xact_lock(863210, hashtext(%s))", (canonical,))
    existing = conn.exec_driver_sql(
        """WITH aliases(event_key) AS (
               SELECT %s::text
               UNION
               SELECT event_key FROM company_events WHERE event_key ~ %s
               UNION
               SELECT candidate->>'event_key' FROM candidate_results WHERE candidate->>'event_key' ~ %s
           )
           SELECT a.event_key FROM aliases a
           JOIN event_state s ON s.event_id=encode(sha256(convert_to(a.event_key, 'UTF8')), 'hex')
           LEFT JOIN events e ON e.event_id=s.event_id
           LEFT JOIN LATERAL (
               SELECT id FROM notifications WHERE event_id=s.event_id ORDER BY id LIMIT 1
           ) first_notice ON TRUE
           ORDER BY first_notice.id NULLS LAST, e.event_id IS NULL, a.event_key<>%s, a.event_key
           LIMIT 1""",
        (canonical, equivalent, equivalent, canonical),
    ).scalar_one_or_none()
    return existing or canonical


def _save_locked_result(conn, document, candidate, event, raw_record_id, detail, *, mark_processed=True):
    stored_document = Jsonb(document.model_dump(mode="json"))
    outcome = "unverified"
    moderation = None
    if candidate.status == "verified":
        moderation = conn.exec_driver_sql("""
            SELECT action FROM admin_reviews
            WHERE target='candidate:' || encode(sha256(convert_to(%s::jsonb::text,'UTF8')), 'hex')
              AND revision=%s
            ORDER BY created_at DESC, id DESC LIMIT 1
        """, (stored_document, candidate.revision)).scalar()
    if moderation in {"hold", "reject"}:
        outcome = "admin_hold" if moderation == "hold" else "admin_rejected"
    elif candidate.status != "unverified":
        if candidate.event_type == "court_enforcement":
            event_key = _stored_court_key(conn, candidate.event_key)
            if event_key != candidate.event_key:
                from backend.pipeline import event_id_for

                candidate = candidate.model_copy(update={"event_key": event_key})
                if detail is not None:
                    detail = {**detail, "event_key": event_key}
                if event is not None:
                    event = event.model_copy(update={"event_id": event_id_for(event_key)})
        outcome = apply_revision(conn, candidate, event, raw_record_id)
    conn.exec_driver_sql(
        """INSERT INTO candidate_results(source_name,document_id,document,candidate,outcome,document_digest)
           SELECT %s, %s, doc, %s, %s, sha256(convert_to(doc::text, 'UTF8'))
           FROM (VALUES (%s::jsonb)) AS input(doc)
           ON CONFLICT (source_name,document_id,document_digest) DO UPDATE
           SET candidate=EXCLUDED.candidate, outcome=EXCLUDED.outcome, processed_at=now()""",
        (document.source.name, document.document_id, Jsonb(candidate.model_dump(mode="json")),
         outcome, stored_document)
    )
    if raw_record_id is not None:
        conn.exec_driver_sql(
            """INSERT INTO company_events(raw_record_id,event_key,revision,status,candidate,outcome)
               VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT(raw_record_id) DO UPDATE SET event_key=EXCLUDED.event_key,
                   revision=EXCLUDED.revision, status=EXCLUDED.status,
                   candidate=EXCLUDED.candidate, outcome=EXCLUDED.outcome""",
            (raw_record_id, candidate.event_key, candidate.revision, candidate.status,
             Jsonb(detail or candidate.model_dump(mode="json")), outcome))
        if event and outcome in {"published", "updated", "unchanged", "already_processed"}:
            conn.exec_driver_sql(
                "INSERT INTO event_sources SELECT event_id,%s,%s FROM events WHERE event_id=%s "
                "AND payload->>'inn'=%s AND payload->>'event_type'=%s ON CONFLICT DO NOTHING",
                (raw_record_id, candidate.evidence, event.event_id, event.inn, event.event_type))
        if mark_processed:
            finish_queue_record(conn, raw_record_id)
    return int(outcome == "published")
