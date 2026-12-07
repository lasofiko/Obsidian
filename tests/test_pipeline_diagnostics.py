from fastapi.testclient import TestClient

from backend.main import app
from backend.source_health import run_tracked_job
from tests.test_backend import isolated_db  # noqa: F401
from tests.test_durable_queue import load_registry, record
from backend.processing import process_queue


def test_readiness_distinguishes_database_from_pipeline_and_source_failure(isolated_db):
    client = TestClient(app)
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 503
    load_registry()
    process_queue(tuple)
    assert client.get("/ready").status_code == 200
    run_tracked_job("broken-source", 60, lambda: False)
    assert client.get("/ready").status_code == 503
    run_tracked_job("broken-source", 60, lambda: True)
    assert client.get("/ready").status_code == 200


def test_queue_status_keeps_retry_and_success_metrics(isolated_db):
    load_registry()

    def fail(*_):
        raise ValueError("private source data")

    process_queue(lambda: [record("bad")], fail)
    report = TestClient(app).get("/api/pipeline/status").json()
    assert report["queue"]["retry_delayed"] == 1
    assert report["queue"]["failed_attempts"] == 1
    assert report["queue"]["oldest_pending_seconds"] >= 0
    assert report["duration_seconds"] >= 0
    assert "private source data" not in repr(report)
