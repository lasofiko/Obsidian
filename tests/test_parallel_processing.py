from threading import Barrier, Event

from sqlalchemy import text

from backend.models.contracts import Candidate
from backend.processing import process_queue
from backend.repositories.registry import engine
from tests.test_backend import isolated_db  # noqa: F401
from tests.test_durable_queue import load_registry, record


def test_local_checks_overlap_but_commit_in_input_order(isolated_db, monkeypatch):
    load_registry()
    monkeypatch.setenv("QUEUE_LOCAL_PARALLELISM", "2")
    both_running = Barrier(2, timeout=3)
    second_finished = Event()
    documents = [record(name).model_copy(update={"metadata": {"document_type": "structured_signal"}})
                 for name in ("first", "second")]

    def validate(raw):
        both_running.wait()
        if raw.source_record_id == "second":
            second_finished.set()
        else:
            assert second_finished.wait(3)
        return Candidate(status="unverified", reason=raw.source_record_id)

    monkeypatch.setattr("backend.signal_inputs.extract_signal", validate)
    outcome = process_queue(lambda: documents)
    assert (outcome["processed"], outcome["errors"]) == (2, [])
    with engine.connect() as conn:
        assert conn.scalars(text("SELECT candidate->>'reason' FROM company_events ORDER BY id")).all() == ["first", "second"]
