import logging
import os
import signal
from threading import Event

from backend.pipeline import run_once


def main():
    interval = int(os.getenv("POLL_INTERVAL_SECONDS", "60"))
    if interval < 1:
        raise ValueError("POLL_INTERVAL_SECONDS должен быть положительным")
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    logging.basicConfig(level=logging.INFO)
    while not stop.is_set():
        logging.info("Новых событий за проход: %s", run_once())
        stop.wait(interval)


if __name__ == "__main__":
    main()
