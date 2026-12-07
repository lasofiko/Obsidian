import logging
import os
import signal
from datetime import datetime, timezone
from threading import Event

from apscheduler.schedulers.background import BackgroundScheduler

from backend.processing import collect_into_queue, process_queue
from backend.recommendation_projection import refresh_recommendations
from backend.service_health import clear_ready, mark_ready
from backend.source_health import initialize_jobs, track_job


def process():
    result = process_queue()
    logging.info("Итог прохода %s: state=%s processed=%s published=%s errors=%s",
                 result.get("id"), result["state"], result.get("processed", 0),
                 result.get("published", 0), len(result.get("errors", [])))


def acquire(collector):
    _, errors = collect_into_queue(collector)
    return not errors


def collect_tenders():
    from collectors.tenders import collect_documents

    return acquire(collect_documents)


def collect_sector():
    from backend.repositories import sector
    from collectors.support_programs import collect_support_programs

    return acquire(lambda: collect_support_programs(tracked_orders=sector.tracked_orders()))


def _import_result(report):
    logging.info("Архив: прочитано байт=%s, статей=%s, результатов=%s, добавлено=%s, ошибок=%s",
                 report.bytes_read, report.article_rows, report.result_rows, report.queued, report.invalid_rows)
    return not report.invalid_rows


def import_news():
    from backend.archive_ingest import import_news as ingest_news
    from backend.signal_inputs import configured_news_paths

    if paths := configured_news_paths():
        return _import_result(ingest_news(*paths))
    return True


def import_official():
    from backend.archive_ingest import import_official as ingest_official

    return _import_result(ingest_official(os.environ["OFFICIAL_SIGNALS_FILE"]))


def register_ingestion_jobs(scheduler, worker_interval):
    interval = int(os.getenv("SOURCE_INGEST_INTERVAL_SECONDS") or str(worker_interval))
    if interval < 0:
        raise ValueError("SOURCE_INGEST_INTERVAL_SECONDS должен быть >= 0")
    jobs = {
        "tenders": collect_tenders,
        "sector": collect_sector,
        "news-import": import_news,
        "official-import": import_official,
        "recommendations": refresh_recommendations,
    }
    schedule = {"recommendations": worker_interval}
    if interval:
        schedule["tenders"] = interval
        if os.getenv("SECTOR_RADAR_ENABLED", "1") == "1":
            schedule["sector"] = interval
        if (os.getenv("NEWS_INPUT_FILE") or os.getenv("NEWS_RESULTS_FILE")
                or os.getenv("NEWS_ARCHIVE_AUTO", "1") == "1"):
            schedule["news-import"] = interval
        if os.getenv("OFFICIAL_SIGNALS_FILE"):
            schedule["official-import"] = interval
    initialize_jobs(jobs, schedule)
    for job_id, seconds in schedule.items():
        scheduler.add_job(track_job(job_id, seconds, jobs[job_id]), "interval", id=job_id, seconds=seconds,
                          max_instances=1, coalesce=True, next_run_time=datetime.now(timezone.utc))


def main():
    clear_ready("worker")
    interval = int(os.getenv("POLL_INTERVAL_SECONDS", "60"))
    if interval < 1:
        raise ValueError("POLL_INTERVAL_SECONDS должен быть положительным")
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(process, "interval", seconds=interval, max_instances=1,
                      coalesce=True, next_run_time=datetime.now(timezone.utc))
    register_ingestion_jobs(scheduler, interval)
    scheduler.start()
    try:
        mark_ready("worker")
        stop.wait()
    finally:
        clear_ready("worker")
        scheduler.shutdown(wait=True)


if __name__ == "__main__":
    main()
