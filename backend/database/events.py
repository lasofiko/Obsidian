import psycopg


def list_events():
    with psycopg.connect(connect_timeout=5) as connection:
        rows = connection.execute(
            "SELECT payload FROM events ORDER BY created_at DESC, event_id"
        ).fetchall()
    return [row[0] for row in rows]
