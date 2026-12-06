import logging
import os
import signal
from datetime import datetime, timezone
from threading import Event

from apscheduler.schedulers.background import BackgroundScheduler

from backend.processing import process_queue
from backend.recommendation_projection import refresh_recommendations
from backend.service_health import clear_ready, mark_ready


def refresh_feed():
    try:
        refresh_recommendations()
    except Exception:
        logging.exception("Не удалось обновить рекомендательную ленту. Задачи сбора продолжатся.")


def process():
    logging.info("Начало прохода worker, источник %s", os.getenv("TENDER_SOURCE", "manifest"))
    refresh_feed()
    try:
        result = process_queue()
    finally:
        refresh_feed()
    logging.info("Итог прохода %s: state=%s processed=%s published=%s errors=%s",
                 result.get("id"), result["state"], result.get("processed", 0),
                 result.get("published", 0), len(result.get("errors", [])))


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
    scheduler.start()
    try:
        mark_ready("worker")
        stop.wait()
    finally:
        clear_ready("worker")
        scheduler.shutdown(wait=True)


if __name__ == "__main__":
    main()
