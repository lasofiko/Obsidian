import logging
import os
import signal
from datetime import datetime, timezone
from threading import Event

from apscheduler.schedulers.background import BackgroundScheduler

from backend.pipeline import run_once


def process():
    logging.info("Новых событий за проход: %s", run_once())


def main():
    interval = int(os.getenv("POLL_INTERVAL_SECONDS", "60"))
    if interval < 1:
        raise ValueError("POLL_INTERVAL_SECONDS должен быть положительным")
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    logging.basicConfig(level=logging.INFO)
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(process, "interval", seconds=interval, max_instances=1,
                      coalesce=True, next_run_time=datetime.now(timezone.utc))
    scheduler.start()
    try:
        stop.wait()
    finally:
        scheduler.shutdown(wait=True)


if __name__ == "__main__":
    main()
