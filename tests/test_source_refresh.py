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
