"""Periodic acquisition into durable archives, independent of the DB worker."""
import argparse
import logging
import os
import signal
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

from apscheduler.schedulers.background import BackgroundScheduler
from backend.archive_health import ArchiveHealth
from backend.service_health import clear_ready, mark_ready

logger = logging.getLogger(__name__)


def refresh_news(raw, sources=(), health=None):
    from collectors.news import main

    on_result = (lambda key, ok: health.report(f"news:{key}", ok)) if health else None
    arguments = ["--output", str(raw)]
    for source in sources:
        arguments.extend(("--source", source))
    return main(arguments, on_source_result=on_result, wait_for_archive=True) == 0


def refresh_vacancies(output, limit):
    from collectors.vacancies import main

    return main(["--output", str(output), "--limit", str(limit)]) == 0


def parse_news(raw, output, limit):
    from ml.news_parser import run_news_batch

    if not raw.is_file():
        return False
    result = run_news_batch(raw, output, limit=limit, update_status=False, reuse_equivalent=True)
    if result.errors:
        logger.warning("Извлечение новостей: %s ошибок; исходные статьи сохранены", result.errors)
        return False
    return True


def verify_news(data_dir):
    from ml.news_verification import verify_pending_tenders

    return verify_pending_tenders(data_dir)


def register_refresh_jobs(scheduler, env=None, *, persist=False):
    from collectors.news import DEFAULT_SOURCES

    env = os.environ if env is None else env
    archive = Path(env.get("SIGNAL_INPUT_DIR", "/app/signal-input"))
    raw, result = env.get("NEWS_INPUT_FILE"), env.get("NEWS_RESULTS_FILE")
    if bool(raw) != bool(result):
        raise ValueError("NEWS_INPUT_FILE и NEWS_RESULTS_FILE задаются вместе")
    raw = Path(raw) if raw else archive / "news.jsonl"
    result = Path(result) if result else archive / "news-events.jsonl"
    if raw.resolve() == result.resolve():
        raise ValueError("Архив исходных статей и результатов должен различаться")
    if int(env.get("NEWS_VERIFY_INTERVAL_SECONDS", "0")) and (
        raw.name != "news.jsonl" or result.name != "news-events.jsonl"
        or raw.parent.resolve() != result.parent.resolve()
    ):
        raise ValueError("Для перепроверки тендерных новостей нужны news.jsonl и news-events.jsonl в одной папке")
    overrides = {
        key: interval for key in ("rbc", "ria")
        if (interval := env.get(f"NEWS_{key.upper()}_INTERVAL_SECONDS"))
    }
    shared = tuple(key for key in DEFAULT_SOURCES if key not in overrides)
    schedules = [
        ("news-collection", env.get("NEWS_COLLECTION_INTERVAL_SECONDS", "0") if shared else "0",
         refresh_news, {"raw": raw, "sources": shared}),
        ("vacancy-collection", env.get("VACANCY_COLLECTION_INTERVAL_SECONDS", "0"), refresh_vacancies,
         {"output": archive / "vacancies.jsonl", "limit": int(env.get("VACANCY_COLLECTION_LIMIT", "100"))}),
        ("news-parse", env.get("NEWS_PARSE_INTERVAL_SECONDS", "0"), parse_news,
         {"raw": raw, "output": result, "limit": int(env.get("NEWS_PARSE_BATCH_SIZE", "10"))}),
        ("news-verify", env.get("NEWS_VERIFY_INTERVAL_SECONDS", "0"), verify_news, {"data_dir": raw.parent}),
    ]
    schedules.extend(
        (f"news-{key}-collection", interval, refresh_news, {"raw": raw, "sources": (key,)})
        for key, interval in overrides.items()
    )
    intervals = [int(interval) for _, interval, _, _ in schedules]
    if any(interval < 0 for interval in intervals):
        raise ValueError("Интервалы источников должны быть >= 0")
    if any(kwargs.get("limit", 1) < 1 for _, _, _, kwargs in schedules):
        raise ValueError("Лимиты источников должны быть положительными")
    now = datetime.now(timezone.utc)
    configured = {}
    health = ArchiveHealth(archive) if persist else None
    for (job_id, _, func, kwargs), interval in zip(schedules, intervals):
        if interval:
            configured[job_id] = interval
            if health:
                if func is refresh_news:
                    configured.update({f"news:{key}": interval for key in kwargs["sources"]})
                    kwargs = {**kwargs, "health": health}
                func = health.track(job_id, func)
            scheduler.add_job(func, "interval", id=job_id, seconds=interval, kwargs=kwargs,
                              max_instances=1, coalesce=True, next_run_time=now)
            logger.info("Источник %s: интервал %s с", job_id, interval)
    if health:
        health.initialize(configured)


def check_archive_access(scheduler):
    """Fail before scheduling writes when a configured archive is inaccessible."""
    for job in scheduler.get_jobs():
        files = set()
        for key in ("raw", "output"):
            if path := job.kwargs.get(key):
                files.add(path)
        if job.func is refresh_news:
            raw = job.kwargs["raw"]
            files.update(raw.with_name(raw.name + suffix) for suffix in (".lock", ".state.json"))
        elif job.id == "news-parse":
            raw, result = job.kwargs["raw"], job.kwargs["output"]
            files.update((raw.with_name(raw.name + ".lock"), raw.with_name(raw.name + ".processing.lock"),
                          result.with_name(result.name + ".retry.json"),
                          result.with_name(result.name + ".index.sqlite3")))
        elif job.id == "news-verify":
            directory = job.kwargs["data_dir"]
            files.update((directory / "news-verification.jsonl", directory / "news-verification.lock"))
        for path in files:
            if not path.parent.is_dir() or not os.access(path.parent, os.R_OK | os.W_OK | os.X_OK):
                raise OSError(f"Недоступен каталог архива {path.parent}; проверьте SOURCE_ARCHIVE_UID/GID")
            if path.exists() and (not path.is_file() or not os.access(path, os.R_OK | os.W_OK)):
                raise OSError(f"Недоступен файл архива {path}; проверьте права доступа")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-archive", action="store_true", help="Validate schedules and access without network calls")
    args = parser.parse_args(argv)
    if not args.check_archive:
        clear_ready("sources")
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    scheduler = BackgroundScheduler(timezone="UTC")
    register_refresh_jobs(scheduler)
    check_archive_access(scheduler)
    if args.check_archive:
        return
    scheduler.remove_all_jobs()
    register_refresh_jobs(scheduler, persist=True)
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    scheduler.start()
    try:
        mark_ready("sources")
        stop.wait()
    finally:
        clear_ready("sources")
        scheduler.shutdown(wait=True)


if __name__ == "__main__":
    main()
