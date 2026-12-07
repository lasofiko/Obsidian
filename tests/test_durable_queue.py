from sqlalchemy import text

from backend.models.contracts import Candidate
from backend.processing import process_queue
from backend.repositories import documents, registry
from shared.contracts import Company, RawRecord
from tests.test_backend import isolated_db  # noqa: F401


def record(source_id):
    return RawRecord(source="Тест", source_record_id=source_id,
                     source_url=f"https://example.org/{source_id}", text="Контрольный документ")


def load_registry():
    registry.import_companies([Company(inn="6163219921", name="Контроль", as_of="2026-12-04")],
                              control_dataset=True)


def state(key):
    with registry.engine.connect() as conn:
        return conn.execute(text("""
            SELECT processing_attempts, next_attempt_at, dead_lettered_at, processed_at, processing_started_at,
                   last_processing_error
            FROM raw_records WHERE id=:key
        """), {"key": key}).mappings().one()


def expire_retry(key):
    with registry.engine.begin() as conn:
        conn.execute(text("UPDATE raw_records SET next_attempt_at=now() WHERE id=:key"), {"key": key})


def test_permanent_failure_is_delayed_quarantined_and_replayed(isolated_db):
    load_registry()
    bad, good = record("bad"), record("good")
    key = documents.save_raw_record(bad)

    def extract(_, raw):
        if raw.source_record_id == "bad":
            raise ValueError("private upstream error")
        return Candidate(status="unverified", reason="Контроль")

    first = process_queue(lambda: [bad, good], extract)
    assert first["processed"] == 1
    assert "private upstream error" not in repr(first)
    initial = state(key)
    assert initial["processing_attempts"] == 1 and initial["next_attempt_at"]
    process_queue(tuple, extract)
    assert state(key)["processing_attempts"] == 1
    for _ in range(4):
        expire_retry(key)
        process_queue(tuple, extract)
    failed = state(key)
    assert failed["processing_attempts"] == 5 and failed["dead_lettered_at"]
    assert failed["last_processing_error"] == "ValueError"
    process_queue(lambda: [bad], extract)
    assert state(key) == failed
    assert documents.requeue_document(key)
    assert not documents.requeue_document(key)
    assert process_queue(tuple, lambda *_: Candidate(status="unverified", reason="Повтор"))["processed"] == 1
    assert state(key)["processed_at"]
    assert not documents.requeue_document(key)


def test_lost_worker_attempt_is_recovered_by_next_lock_owner(isolated_db):
    load_registry()
    key = documents.save_raw_record(record("interrupted"))
    assert documents.start_attempt(key)
    report = process_queue(tuple, lambda *_: Candidate(status="unverified", reason="Повтор"))
    assert report["processed"] == 0
    recovered = state(key)
    assert recovered["processing_attempts"] == 1
    assert recovered["processing_started_at"] is None
    assert recovered["last_processing_error"] == "worker_interrupted"
    expire_retry(key)
    assert process_queue(tuple, lambda *_: Candidate(status="unverified", reason="Повтор"))["processed"] == 1


def test_preexisting_invalid_payload_does_not_block_valid_row(isolated_db):
    load_registry()
    bad = documents.save_raw_record(record("corrupt"))
    good = documents.save_raw_record(record("valid"))
    with registry.engine.begin() as conn:
        conn.execute(text("UPDATE raw_records SET payload='{}'::jsonb WHERE id=:key"), {"key": bad})
    report = process_queue(tuple, lambda *_: Candidate(status="unverified", reason="Контроль"))
    assert report["processed"] == 1
    assert state(bad)["dead_lettered_at"]
    assert state(good)["processed_at"]


def test_retry_delay_doubles_and_respects_provider_delay():
    assert documents.retry_delay(1) == 30
    assert documents.retry_delay(3) == 120
    assert documents.retry_delay(50) == 3600
    assert documents.retry_delay(1, retry_after=7200) == 7200


def test_worker_kill_recovers_claim_and_releases_lock(isolated_db, tmp_path):
    import subprocess
    import sys
    from time import monotonic, sleep

    load_registry()
    key = documents.save_raw_record(record("killed"))
    started = tmp_path / "started"
    child = subprocess.Popen([sys.executable, "-c", """
from pathlib import Path
import sys
from threading import Event
from backend.processing import process_queue

def extract(*_):
    Path(sys.argv[1]).touch()
    Event().wait()

process_queue(extract=extract)
""", str(started)])
    try:
        until = monotonic() + 10
        while not started.exists() and child.poll() is None and monotonic() < until:
            sleep(0.02)
        assert started.exists()
        assert process_queue(tuple)["state"] == "busy"
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)
    report = process_queue(tuple)
    assert report["state"] == "finished"
    assert state(key)["last_processing_error"] == "worker_interrupted"


def test_upgrade_preserves_existing_payload_and_processed_state(isolated_db):
    from alembic import command
    from alembic.config import Config

    config = Config("alembic.ini")
    command.downgrade(config, "0015")
    queued, processed = record("queued"), record("processed")
    with registry.engine.begin() as conn:
        for index, value in enumerate((queued, processed)):
            conn.execute(text("""
                INSERT INTO raw_records(id, source, source_record_id, digest, payload, processed_at)
                VALUES (:id, :source, :source_id, :source_id, CAST(:payload AS jsonb),
                        CASE WHEN :finished THEN now() END)
            """), dict(id=index + 1, source=value.source, source_id=value.source_record_id,
                       payload=value.model_dump_json(), finished=index == 1))
    command.upgrade(config, "head")
    with registry.engine.connect() as conn:
        rows = conn.execute(text("SELECT payload, processed_at FROM raw_records ORDER BY id")).all()
    assert [RawRecord.model_validate(payload) for payload, _ in rows] == [queued, processed]
    assert rows[0][1] is None and rows[1][1] is not None
    assert [key for key, _ in documents.pending_records()] == [1]


def test_publication_and_queue_completion_roll_back_together(isolated_db, monkeypatch):
    from backend.database import events

    load_registry()
    raw = record("atomic")
    key = documents.save_raw_record(raw)
    candidate = Candidate(status="verified", reason="Контрольный результат", event_key="atomic",
                          event_type="construction_tender_won", inn="6163219921", company_name="Контроль",
                          description=raw.text, evidence=raw.text)
    original_notify = events.notify

    def fail_notify(*_):
        raise RuntimeError("interrupted inside transaction")

    monkeypatch.setattr(events, "notify", fail_notify)
    assert process_queue(tuple, lambda *_: candidate)["state"] == "error"
    with registry.engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM company_events")) == 0
        assert conn.scalar(text("SELECT count(*) FROM events")) == 0
        assert conn.scalar(text("SELECT count(*) FROM notifications")) == 0
    assert state(key)["processed_at"] is None
    expire_retry(key)
    monkeypatch.setattr(events, "notify", original_notify)
    assert process_queue(tuple, lambda *_: candidate)["published"] == 1
    assert process_queue(lambda: [raw], lambda *_: candidate)["published"] == 0
    with registry.engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM notifications")) == 1


def test_slow_acquisition_does_not_hold_processing_lock(isolated_db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from backend.source_health import run_tracked_job
    from backend.worker import acquire

    load_registry()
    documents.save_raw_record(record("already-queued"))
    started, release = Event(), Event()

    def slow():
        started.set()
        if not release.wait(5):
            raise TimeoutError
        return [record("newly-acquired")]

    with ThreadPoolExecutor() as pool:
        future = pool.submit(run_tracked_job, "slow-test", 60, acquire, collector=slow)
        try:
            assert started.wait(5)
            assert process_queue(tuple, lambda *_: Candidate(status="unverified", reason="Контроль"))["processed"] == 1
        finally:
            release.set()
        future.result(timeout=5)
    assert process_queue(tuple, lambda *_: Candidate(status="unverified", reason="Контроль"))["processed"] == 1


def test_duplicate_ingest_does_not_rewrite_raw_row(isolated_db):
    raw = record("duplicate")
    key = documents.save_raw_record(raw)
    with registry.engine.connect() as conn:
        original = conn.scalar(text("SELECT xmin FROM raw_records WHERE id=:key"), {"key": key})
    assert documents.save_raw_record(raw) == key
    with registry.engine.connect() as conn:
        assert conn.scalar(text("SELECT xmin FROM raw_records WHERE id=:key"), {"key": key}) == original
