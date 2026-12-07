from fastapi.testclient import TestClient

from backend.main import app
from backend.models.contracts import Candidate
from backend.processing import process_queue
from backend.repositories.documents import save_raw_record
from backend.source_health import run_tracked_job
from tests.test_backend import isolated_db  # noqa: F401
from tests.test_durable_queue import load_registry, record


def test_data_status_separates_pipeline_stages_and_omits_errors(isolated_db, monkeypatch):
    monkeypatch.setattr("backend.pipeline_monitor.DATA_COUNTS_TTL", 0)
    client = TestClient(app)
    assert client.get("/api/data-status").json()["state"] == "starting"

    load_registry()
    process_queue(lambda: [record("processed")], lambda *_: Candidate(status="unverified", reason="Контроль"))
    save_raw_record(record("queued"))

    def fail():
        raise RuntimeError("private source error")

    run_tracked_job("tenders", 60, fail)
    metrics = client.get("/api/data-status").json()
    assert metrics["state"] == "degraded"
    assert (metrics["collected_documents"], metrics["processed_documents"],
            metrics["pending_documents"], metrics["verified_events"]) == (2, 1, 1, 0)
    assert metrics["last_successful_run_at"]
    assert metrics["sources"] == [{"name": "Закупки", "state": "degraded", "last_success_at": None}]
    assert "private source error" not in repr(metrics)
