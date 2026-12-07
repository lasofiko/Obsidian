import pytest
from apscheduler.schedulers.background import BackgroundScheduler

from backend.source_refresh import register_refresh_jobs


def test_source_jobs_have_independent_intervals(tmp_path):
    scheduler = BackgroundScheduler(timezone="UTC")
    register_refresh_jobs(scheduler, {
        "SIGNAL_INPUT_DIR": str(tmp_path),
        "NEWS_COLLECTION_INTERVAL_SECONDS": "1800",
        "VACANCY_COLLECTION_INTERVAL_SECONDS": "3600",
    })
    jobs = {job.id: job for job in scheduler.get_jobs()}
    assert set(jobs) == {"news-collection", "vacancy-collection"}
    assert jobs["news-collection"].trigger.interval.total_seconds() == 1800
    assert jobs["vacancy-collection"].trigger.interval.total_seconds() == 3600
    assert all(j.max_instances == 1 and j.coalesce for j in jobs.values())


def test_parser_is_opt_in_and_bounded(tmp_path):
    scheduler = BackgroundScheduler(timezone="UTC")
    register_refresh_jobs(scheduler, {
        "SIGNAL_INPUT_DIR": str(tmp_path),
        "NEWS_PARSE_INTERVAL_SECONDS": "300",
        "NEWS_PARSE_BATCH_SIZE": "7",
    })
    job, = scheduler.get_jobs()
    assert job.id == "news-parse"
    assert job.kwargs["limit"] == 7
    assert job.kwargs["raw"] == tmp_path / "news.jsonl"


def test_disabled_and_invalid_intervals():
    scheduler = BackgroundScheduler(timezone="UTC")
    register_refresh_jobs(scheduler, {})
    assert scheduler.get_jobs() == []
    with pytest.raises(ValueError):
        register_refresh_jobs(scheduler, {"NEWS_COLLECTION_INTERVAL_SECONDS": "-1"})


def test_tender_news_verification_is_periodic_without_model(tmp_path):
    scheduler = BackgroundScheduler(timezone="UTC")
    register_refresh_jobs(scheduler, {
        "SIGNAL_INPUT_DIR": str(tmp_path),
        "NEWS_VERIFY_INTERVAL_SECONDS": "1800",
    })
    job, = scheduler.get_jobs()
    assert job.id == "news-verify"
    assert job.kwargs["data_dir"] == tmp_path
    assert job.trigger.interval.total_seconds() == 1800
    assert job.max_instances == 1


def test_archive_scheduler_health_keeps_last_success_and_current_error(tmp_path):
    from backend.archive_health import ArchiveHealth

    health = ArchiveHealth(tmp_path)
    health.initialize({"news-collection": 60})
    assert health.status()[0]["state"] == "starting"
    health.track("news-collection", lambda: True)()
    success = health.status()[0]
    assert success["state"] == "ok" and success["successes"] == 1
    health.track("news-collection", lambda: False)()
    failure = health.status()[0]
    assert failure["state"] == "failed" and failure["errors"] == 1
    assert failure["last_success_at"] == success["last_success_at"]


def test_news_overrides_replace_default_cadence_once_per_source(tmp_path):
    from collectors.news import DEFAULT_SOURCES

    scheduler = BackgroundScheduler(timezone="UTC")
    register_refresh_jobs(scheduler, {
        "SIGNAL_INPUT_DIR": str(tmp_path),
        "NEWS_COLLECTION_INTERVAL_SECONDS": "1800",
        "NEWS_RBC_INTERVAL_SECONDS": "600",
        "NEWS_RIA_INTERVAL_SECONDS": "0",
    }, persist=True)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    assert set(jobs) == {"news-collection", "news-rbc-collection"}
    assert tuple(jobs["news-collection"].kwargs["sources"]) == tuple(
        key for key in DEFAULT_SOURCES if key not in {"rbc", "ria"}
    )
    assert jobs["news-rbc-collection"].kwargs["sources"] == ("rbc",)
    assert jobs["news-rbc-collection"].trigger.interval.total_seconds() == 600

    from backend.archive_health import ArchiveHealth

    statuses = {row["job_id"]: row for row in ArchiveHealth(tmp_path).status()}
    assert statuses["news:rbc"]["interval_seconds"] == 600
    assert "news:ria" not in statuses


def test_scheduled_news_waits_for_shared_archive_writer(tmp_path, monkeypatch):
    from backend.source_refresh import refresh_news

    calls = []

    def collect(args, *, wait_for_archive, **_):
        calls.append((args, wait_for_archive))
        return 0

    monkeypatch.setattr("collectors.news.main", collect)
    assert refresh_news(tmp_path / "news.jsonl", sources=("rbc",))
    assert calls == [(["--output", str(tmp_path / "news.jsonl"), "--source", "rbc"], True)]
