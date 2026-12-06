import os

import pytest
from apscheduler.schedulers.background import BackgroundScheduler

from backend.service_health import clear_ready, is_ready, mark_ready
from backend.source_refresh import check_archive_access, register_refresh_jobs


def test_readiness_marker_tracks_process_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTSCOPE_READY_DIR", str(tmp_path))
    assert not is_ready("worker")
    mark_ready("worker")
    assert is_ready("worker")
    assert not is_ready("sources")
    (tmp_path / "factscope-worker.ready").write_text("-1")
    assert not is_ready("worker")
    mark_ready("worker")
    assert (tmp_path / "factscope-worker.ready").read_text() == str(os.getpid())
    clear_ready("worker")
    assert not is_ready("worker")


def test_enabled_sources_require_existing_writable_archive(tmp_path):
    scheduler = BackgroundScheduler(timezone="UTC")
    register_refresh_jobs(scheduler, {"SIGNAL_INPUT_DIR": str(tmp_path / "missing"),
                                     "NEWS_COLLECTION_INTERVAL_SECONDS": "1800"})
    with pytest.raises(OSError):
        check_archive_access(scheduler)
    (tmp_path / "missing").mkdir()
    check_archive_access(scheduler)
    assert list((tmp_path / "missing").iterdir()) == []


def test_disabled_sources_do_not_require_archive(tmp_path):
    scheduler = BackgroundScheduler(timezone="UTC")
    register_refresh_jobs(scheduler, {"SIGNAL_INPUT_DIR": str(tmp_path / "missing")})
    check_archive_access(scheduler)
