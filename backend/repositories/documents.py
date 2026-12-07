import hashlib
import json

from sqlalchemy import text

from backend.repositories.registry import engine
from shared.contracts import RawRecord


def _record_data(record):
    payload = record.model_dump(mode="json")
    content = {key: value for key, value in payload.items() if key != "collected_at"}
    return dict(source=record.source, source_id=record.source_record_id, payload=payload,
                digest=hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest())


def save_raw_record(record: RawRecord) -> int:
    data = _record_data(record)
    identity = {key: data[key] for key in ("source", "source_id", "digest")}
    lookup = text("""
        SELECT id FROM raw_records
        WHERE source=:source AND source_record_id=:source_id AND digest=:digest
    """)
    with engine.begin() as conn:
        existing_id = conn.scalar(lookup, identity)
        if existing_id is not None:
            return existing_id
        key = conn.scalar(text("""
            INSERT INTO raw_records(source, source_record_id, digest, payload)
            VALUES (:source, :source_id, :digest, CAST(:payload AS jsonb))
            ON CONFLICT(source, source_record_id, digest) DO NOTHING
            RETURNING id
        """), {**identity, "payload": record.model_dump_json()})
        # A concurrent producer may have inserted the identity after the first read.
        return key if key is not None else conn.execute(lookup, identity).scalar_one()


def save_raw_batch(conn, records):
    encoded = [_record_data(record) for record in records]
    if not encoded:
        return 0
    return conn.execute(text("""
        INSERT INTO raw_records(source, source_record_id, digest, payload)
        SELECT fresh.source, fresh.source_id, fresh.digest, fresh.payload
        FROM jsonb_to_recordset(CAST(:rows AS jsonb))
             AS fresh(source text, source_id text, digest text, payload jsonb)
        WHERE NOT EXISTS (SELECT FROM raw_records r WHERE r.source=fresh.source
                            AND r.source_record_id=fresh.source_id AND r.digest=fresh.digest)
        ON CONFLICT (source, source_record_id, digest) DO NOTHING
    """), {"rows": json.dumps(encoded, ensure_ascii=False)}).rowcount


MAX_ATTEMPTS = 5


def retry_delay(attempt, retry_after=0):
    return max(retry_after or 0, min(3600, 30 * 2 ** min(max(attempt - 1, 0), 7)))


def last_record_id():
    with engine.connect() as conn:
        return conn.scalar(text("SELECT coalesce(max(id), 0) FROM raw_records"))


def pending_records(limit=100, after=0, through=None):
    with engine.connect() as conn:
        return conn.execute(text("""
            SELECT id, payload FROM raw_records
            WHERE processed_at IS NULL AND dead_lettered_at IS NULL
              AND processing_started_at IS NULL AND id > :after
              AND id <= COALESCE(:through, 9223372036854775807)
              AND (next_attempt_at IS NULL OR next_attempt_at <= now())
            ORDER BY id LIMIT :limit
        """), {"limit": limit, "after": after, "through": through}).all()


def start_attempt(key, run_id=None):
    with engine.begin() as conn:
        attempt = conn.scalar(text("""
            UPDATE raw_records SET processing_attempts=processing_attempts+1,
                processing_started_at=clock_timestamp(), next_attempt_at=NULL, processing_run_id=:run
            WHERE id=:key AND processed_at IS NULL AND dead_lettered_at IS NULL
              AND processing_started_at IS NULL AND (next_attempt_at IS NULL OR next_attempt_at <= now())
              AND (CAST(:run AS bigint) IS NULL OR EXISTS (SELECT FROM pipeline_runs WHERE id=:run AND finished_at IS NULL))
            RETURNING processing_attempts
        """), {"key": key, "run": run_id})
        if attempt is not None and run_id is not None:
            conn.execute(text("UPDATE pipeline_runs SET last_progress_at=clock_timestamp() WHERE id=:run"),
                         {"run": run_id})
        return attempt


def fail_attempt(key, attempt, error, *, run_id=None, permanent=False, retry_after=None):
    with engine.begin() as conn:
        _fail_attempt(conn, key, attempt, error, run_id, permanent, retry_after)


def _fail_attempt(conn, key, attempt, error, run_id, permanent=False, retry_after=None):
    dead = permanent or attempt >= MAX_ATTEMPTS
    conn.execute(text("""
        UPDATE raw_records SET last_processing_error=:error, processing_started_at=NULL, processing_run_id=NULL,
            processing_failures=processing_failures+1,
            dead_lettered_at=CASE WHEN :dead THEN now() END,
            next_attempt_at=CASE WHEN NOT :dead THEN now()+make_interval(secs => :delay) END
        WHERE id=:key AND processing_started_at IS NOT NULL AND processed_at IS NULL
          AND processing_run_id IS NOT DISTINCT FROM :run
    """), dict(key=key, error=error, run=run_id, dead=dead, delay=retry_delay(attempt, retry_after)))
    return dead


def defer_attempt(key, *, run_id, retry_after=None, error=None):
    # A shared dependency failed or was skipped. It is not a document failure.
    with engine.begin() as conn:
        changed = conn.execute(text("""
            UPDATE raw_records SET processing_attempts=processing_attempts-1, processing_started_at=NULL, processing_run_id=NULL,
                last_processing_error=COALESCE(:error, last_processing_error),
                next_attempt_at=CASE WHEN :error IS NOT NULL THEN now()+make_interval(secs => :delay) END
            WHERE id=:key AND processing_started_at IS NOT NULL AND processed_at IS NULL
              AND processing_run_id=:run
        """), dict(key=key, run=run_id, error=error, delay=retry_delay(1, retry_after))).rowcount
        if changed and error:
            conn.execute(text("""
                INSERT INTO processing_cooldowns (dependency, retry_at)
                VALUES ('tender_model', now()+make_interval(secs => :delay))
                ON CONFLICT(dependency) DO UPDATE SET retry_at=greatest(processing_cooldowns.retry_at, excluded.retry_at)
            """), {"delay": retry_delay(1, retry_after)})


def model_in_cooldown():
    with engine.connect() as conn:
        return bool(conn.scalar(text("""
            SELECT retry_at > now() FROM processing_cooldowns WHERE dependency='tender_model'
        """)))


def recover_attempts(conn):
    rows = conn.execute(text("""
        SELECT id, processing_attempts, processing_run_id FROM raw_records
        WHERE processed_at IS NULL AND processing_started_at IS NOT NULL ORDER BY id FOR UPDATE
    """)).all()
    for key, attempt, run_id in rows:
        _fail_attempt(conn, key, attempt, "worker_interrupted", run_id)
    return len(rows)


def owns_claim(conn, key, run_id):
    return conn.scalar(text("""
        SELECT processing_run_id FROM raw_records
        WHERE id=:key AND processed_at IS NULL AND processing_started_at IS NOT NULL FOR UPDATE
    """), {"key": key}) == run_id


def mark_processed(conn, key):
    conn.execute(text("""
        UPDATE raw_records SET processed_at=now(), processing_started_at=NULL, processing_run_id=NULL,
            next_attempt_at=NULL, dead_lettered_at=NULL
        WHERE id=:key
    """), {"key": key})


def requeue_document(key):
    with engine.begin() as conn:
        return conn.execute(text("""
            UPDATE raw_records SET processing_attempts=0, next_attempt_at=NULL, dead_lettered_at=NULL
            WHERE id=:key AND processed_at IS NULL AND processing_started_at IS NULL
              AND (dead_lettered_at IS NOT NULL OR next_attempt_at IS NOT NULL)
        """), {"key": key}).rowcount == 1


def requeue_unverified_document(key):
    """Retry the latest unverified source revision after an operator fixes its input."""
    with engine.begin() as conn:
        if not conn.exec_driver_sql("SELECT pg_try_advisory_xact_lock(6247981)").scalar_one():
            return False
        return conn.execute(text("""
            UPDATE raw_records r SET processed_at=NULL, processing_attempts=0, next_attempt_at=NULL
            FROM company_events ce
            WHERE r.id=:key AND r.processed_at IS NOT NULL AND r.processing_started_at IS NULL
              AND ce.raw_record_id=r.id AND ce.status='unverified' AND ce.outcome='unverified'
              AND NOT EXISTS (SELECT FROM raw_records newer
                  WHERE newer.source=r.source AND newer.source_record_id=r.source_record_id AND newer.id>r.id)
              AND NOT EXISTS (
                  SELECT FROM candidate_results c JOIN admin_reviews a
                    ON a.target='candidate:' || encode(c.document_digest,'hex') AND a.revision=ce.revision
                  WHERE c.document_id=r.source_record_id AND c.source_name=r.source
                    AND c.document->>'text'=r.payload->>'text'
                    AND c.document#>>'{source,url}'=r.payload->>'source_url'
                    AND a.action IN ('hold','reject'))
        """), {"key": key}).rowcount == 1


def later_cancellations(purchase_number, published_at):
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT r.id, r.payload FROM raw_records r
            LEFT JOIN company_events ce ON ce.raw_record_id=r.id
            WHERE r.payload#>>'{metadata,protocol,kind}'='cancellation'
              AND r.payload#>>'{metadata,protocol,purchase_number}' ~ '^([0-9]{11}|[0-9]{19})$'
              AND r.payload#>>'{metadata,protocol,purchase_number}'=:purchase_number
              AND (r.payload->>'published_at')::timestamptz > :published_at
              AND (r.processed_at IS NULL OR ce.status='unverified')
            ORDER BY (r.payload->>'published_at')::timestamptz, r.id
        """), {"purchase_number": purchase_number, "published_at": published_at})
        return [(key, RawRecord.model_validate(payload)) for key, payload in rows]
