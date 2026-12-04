import psycopg
from psycopg.types.json import Jsonb


def list_events():
    with psycopg.connect(connect_timeout=5) as connection:
        rows = connection.execute(
            "SELECT payload FROM events ORDER BY created_at DESC, event_id"
        ).fetchall()
    return [row[0] for row in rows]


def list_candidates():
    with psycopg.connect(connect_timeout=5) as conn:
        rows = conn.execute(
            "SELECT document_id, document->'source', candidate, outcome FROM candidate_results "
            "ORDER BY processed_at DESC, source_name, document_id"
        ).fetchall()
    return [dict(document_id=d, source=s, candidate=c, outcome=o) for d, s, c, o in rows]


def list_notifications(after):
    with psycopg.connect(connect_timeout=5) as conn:
        rows = conn.execute(
            "SELECT id, event_id, revision, kind, payload FROM notifications "
            "WHERE id > %s ORDER BY id LIMIT 100", (after,)
        ).fetchall()
    return [dict(id=i, event_id=e, revision=r, kind=k, payload=p) for i, e, r, k, p in rows]


def apply_revision(conn, candidate, event):
    from backend.pipeline import event_id_for

    event_id = event_id_for(candidate.event_key)
    conn.execute("INSERT INTO event_state (event_id) VALUES (%s) ON CONFLICT DO NOTHING", (event_id,))
    revision, = conn.execute("SELECT revision FROM event_state WHERE event_id=%s FOR UPDATE",
                             (event_id,)).fetchone()
    if candidate.revision <= revision:
        return "already_processed" if candidate.revision == revision else "stale"

    conn.execute("UPDATE event_state SET revision=%s WHERE event_id=%s", (candidate.revision, event_id))
    previous = conn.execute("SELECT payload FROM events WHERE event_id=%s", (event_id,)).fetchone()
    if event:
        payload = event.model_dump(mode="json")
        conn.execute("INSERT INTO events (event_id,payload) VALUES (%s,%s) "
                     "ON CONFLICT (event_id) DO UPDATE SET payload=EXCLUDED.payload",
                     (event_id, Jsonb(payload)))
        kind = "updated" if previous else "published"
        if previous and previous[0] == payload:
            return "unchanged"
    else:
        conn.execute("DELETE FROM events WHERE event_id=%s", (event_id,))
        kind = "cancelled" if candidate.status == "cancelled" else "no_matching_rule"
        if not previous:
            return kind
        payload = {"reason": candidate.reason}

    # Serialize ID allocation through commit so a polling cursor cannot skip a late commit.
    conn.execute("LOCK TABLE notifications IN SHARE ROW EXCLUSIVE MODE")
    notification_id, = conn.execute(
        "INSERT INTO notifications(event_id,revision,kind,payload) VALUES (%s,%s,%s,%s) RETURNING id",
        (event_id, candidate.revision, kind, Jsonb(payload))
    ).fetchone()
    conn.execute("SELECT pg_notify('obsidian_events', %s)", (str(notification_id),))
    return kind


def save_result(document, candidate, event):
    with psycopg.connect(connect_timeout=5) as conn:
        outcome = "unverified"
        if candidate.status != "unverified":
            outcome = apply_revision(conn, candidate, event)
        conn.execute(
            "INSERT INTO candidate_results(source_name,document_id,document,candidate,outcome) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (source_name,document_id) DO UPDATE "
            "SET document=EXCLUDED.document, candidate=EXCLUDED.candidate, outcome=EXCLUDED.outcome, "
            "processed_at=now()",
            (document.source.name, document.document_id, Jsonb(document.model_dump(mode="json")),
             Jsonb(candidate.model_dump(mode="json")), outcome)
        )
    return int(outcome == "published")
