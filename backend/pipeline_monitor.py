"""Operational measurements from PostgreSQL, separate from HTTP liveness."""
import os
from threading import Lock
from time import monotonic

from sqlalchemy import text

from backend.archive_health import ArchiveHealth


def latest_run(conn):
    row = conn.execute(text("""
        SELECT *, extract(epoch FROM COALESCE(finished_at, now())-started_at) AS duration_seconds,
               (error IS NOT NULL) AS has_errors
        FROM pipeline_runs ORDER BY id DESC LIMIT 1
    """)).mappings().first()
    return dict(row) if row else None


def source_status(conn):
    stored = [dict(row) for row in conn.execute(text("""
        SELECT *, CASE WHEN last_success_at IS NULL THEN
            CASE WHEN errors > 0 THEN 'failed' ELSE 'starting' END
          WHEN last_success_at < now()-make_interval(secs => greatest(interval_seconds*3.0, 120)) THEN 'stale'
          WHEN last_error IS NOT NULL THEN 'failed' ELSE 'ok' END AS state
        FROM source_job_health WHERE enabled ORDER BY job_id
    """)).mappings()]
    archive = ArchiveHealth(os.getenv("SIGNAL_INPUT_DIR", "/app/signal-input"))
    return stored + archive.status()


def queue_status(conn):
    return dict(conn.execute(text("""
        SELECT count(*) FILTER (WHERE processed_at IS NULL AND dead_lettered_at IS NULL) AS pending,
               count(*) FILTER (WHERE processed_at IS NULL AND dead_lettered_at IS NOT NULL) AS dead_letter,
               count(*) FILTER (WHERE processed_at IS NULL AND next_attempt_at > now()) AS retry_delayed,
               count(*) FILTER (WHERE processed_at IS NULL AND processing_started_at IS NOT NULL) AS in_progress,
               count(*) FILTER (WHERE processed_at IS NOT NULL) AS processed,
               coalesce(sum(processing_failures), 0)::bigint AS failed_attempts,
               coalesce(extract(epoch FROM now() - min(enqueued_at)
                    FILTER (WHERE processed_at IS NULL AND dead_lettered_at IS NULL)), 0) AS oldest_pending_seconds
        FROM raw_records
    """)).mappings().one())


def worker_current(conn):
    max_age = max(120, int(os.getenv("POLL_INTERVAL_SECONDS", "60")) * 3)
    return bool(conn.scalar(text("""
        SELECT EXISTS (
            SELECT FROM pipeline_runs WHERE id=(SELECT max(id) FROM pipeline_runs)
              AND COALESCE(finished_at, last_progress_at) > now()-make_interval(secs => :max_age)
              AND COALESCE(error, '') NOT LIKE 'Проход прерван%'
        )
    """), {"max_age": max_age}))


def readiness(conn, *, run=None, sources=None):
    if run is None:
        run = latest_run(conn)
    if sources is None:
        sources = source_status(conn)
    failures = []
    registry = conn.scalar(text("SELECT EXISTS (SELECT FROM company_registry_snapshot) "
                                "OR EXISTS (SELECT FROM control_registry_import)"))
    if not registry:
        failures.append("registry_missing")
    if not worker_current(conn):
        failures.append("worker_stale")
    oldest, dead_letter = conn.execute(text("""
        SELECT (SELECT enqueued_at FROM raw_records WHERE processed_at IS NULL AND dead_lettered_at IS NULL
                ORDER BY enqueued_at LIMIT 1) < now()-make_interval(secs => :age),
               EXISTS (SELECT FROM raw_records WHERE dead_lettered_at IS NOT NULL)
    """), {"age": int(os.getenv("QUEUE_MAX_AGE_SECONDS", "900"))}).one()
    if oldest:
        failures.append("queue_stale")
    if dead_letter:
        failures.append("documents_in_dead_letter")
    if any(source["state"] != "ok" for source in sources):
        failures.append("source_degraded")
    if run and run["has_errors"] and not run["processed"]:
        failures.append("processing_errors")
    if conn.scalar(text("SELECT EXISTS (SELECT FROM recommendation_projection_errors)")):
        failures.append("recommendation_projection_errors")
    return failures


DATA_COUNTS_TTL = 15
_counts = {}
_counts_lock = Lock()
PUBLIC_SOURCE_NAMES = {
    "tenders": "Закупки",
    "sector": "Отраслевые программы",
    "vacancy-collection": "Работа России",
    "official-import": "Официальные выгрузки",
}


def _document_counts(conn):
    scope = conn.execute(text("SELECT current_database(), current_schema()")).one()
    with _counts_lock:
        cached = _counts.get(scope)
        if cached and monotonic() - cached[0] < DATA_COUNTS_TTL:
            return cached[1]
        counts = dict(conn.execute(text("""
            SELECT count(*) AS collected_documents, count(processed_at) AS processed_documents,
                   count(*) FILTER (WHERE processed_at IS NULL AND dead_lettered_at IS NULL) AS pending_documents
            FROM raw_records
        """)).mappings().one())
        if len(_counts) >= 16:
            _counts.pop(next(iter(_counts)))
        _counts[scope] = monotonic(), counts
        return counts


def _public_sources(sources):
    from collectors.news import SOURCES

    for source in sources:
        identifier = source["job_id"]
        definition = SOURCES.get(identifier.removeprefix("news:")) if identifier.startswith("news:") else None
        name = definition.name if definition else PUBLIC_SOURCE_NAMES.get(identifier)
        if name:
            state = {"ok": "current", "starting": "starting"}.get(source["state"], "degraded")
            yield {"name": name, "state": state, "last_success_at": source.get("last_success_at")}


def public_data_status(conn):
    run = latest_run(conn)
    sources = source_status(conn)
    counts = _document_counts(conn)
    last_success = conn.scalar(text("""
        SELECT finished_at FROM pipeline_runs
        WHERE finished_at IS NOT NULL AND error IS NULL AND NOT waiting_for_registry
        ORDER BY finished_at DESC LIMIT 1
    """))
    if not run:
        state = "starting"
    elif readiness(conn, run=run, sources=sources):
        state = "degraded"
    elif not run["finished_at"]:
        state = "updating"
    else:
        state = "current"
    return {**counts, "verified_events": conn.scalar(text("SELECT count(*) FROM visible_events")),
            "state": state, "last_run_finished_at": run["finished_at"] if run else None,
            "last_successful_run_at": last_success, "sources": list(_public_sources(sources))}
