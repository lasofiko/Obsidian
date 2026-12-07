"""Persist source outcomes and isolate scheduled jobs that share a database."""
from functools import partial
import json
import logging
from time import monotonic

from sqlalchemy import text

from backend.repositories.registry import engine

logger = logging.getLogger(__name__)


def register_source_health(job_id, interval):
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO source_job_health(job_id, interval_seconds) VALUES (:job, :interval)
            ON CONFLICT(job_id) DO UPDATE SET interval_seconds=excluded.interval_seconds, enabled=true
        """), {"job": job_id, "interval": interval})


def initialize_jobs(known_ids, configured):
    with engine.begin() as conn:
        conn.execute(text("""
            UPDATE source_job_health SET enabled=false WHERE job_id=ANY(:ids) AND NOT job_id=ANY(:active)
        """), {"ids": list(known_ids), "active": list(configured)})
    for job_id, interval in configured.items():
        register_source_health(job_id, interval)


def _finish_source(conn, job_id, error):
    conn.execute(text("""
        UPDATE source_job_health SET last_finished_at=clock_timestamp(), last_error=:error,
            last_success_at=CASE WHEN CAST(:error AS text) IS NULL THEN clock_timestamp() ELSE last_success_at END,
            successes=successes+CASE WHEN CAST(:error AS text) IS NULL THEN 1 ELSE 0 END,
            errors=errors+CASE WHEN CAST(:error AS text) IS NULL THEN 0 ELSE 1 END
        WHERE job_id=:job
    """), {"job": job_id, "error": error})


def run_tracked_job(job_id, interval, function, **kwargs):
    started = monotonic()
    register_source_health(job_id, interval)
    with engine.begin() as lock:
        if not lock.scalar(text("SELECT pg_try_advisory_xact_lock(6247982, hashtext(:job))"), {"job": job_id}):
            return
        with engine.begin() as conn:
            conn.execute(text("UPDATE source_job_health SET last_started_at=clock_timestamp() WHERE job_id=:job"),
                         {"job": job_id})
        try:
            error = "source_reported_failure" if function(**kwargs) is False else None
        except Exception as exc:
            error = type(exc).__name__
        with engine.begin() as conn:
            _finish_source(conn, job_id, error)
    logger.log(logging.WARNING if error else logging.INFO, "%s", json.dumps({
        "event": "source_refresh", "job": job_id, "error": error,
        "duration_ms": round((monotonic() - started) * 1000),
    }))


def track_job(job_id, interval, function):
    return partial(run_tracked_job, job_id, interval, function)
