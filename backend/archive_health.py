"""Publish scheduler status through the shared archive without database credentials."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import partial
import fcntl
import json
import logging
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from time import monotonic

logger = logging.getLogger(__name__)
JOB_ID = re.compile(r"[a-z0-9:_-]{1,80}")


def now():
    return datetime.now(timezone.utc)


def _read(path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}


def _write(path, data):
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(data, file)
            file.close()
            # The archive producer and the read-only API may use different UIDs.
            temporary.chmod(0o644)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class ArchiveHealth:
    def __init__(self, archive):
        self.directory = Path(archive) / ".factscope-health"

    def initialize(self, jobs):
        if not jobs and not self.directory.is_dir():
            return
        self.directory.mkdir(mode=0o755, exist_ok=True)
        _write(self.directory / "jobs.json", jobs)

    def report(self, job_id, ok, error=None):
        path = self.directory / f"{job_id}.json"
        row = _read(path)
        timestamp = now().isoformat()
        row["last_finished_at"] = timestamp
        row["last_error"] = None if ok else error or "source_reported_failure"
        key = "successes" if ok else "errors"
        row[key] = row.get(key, 0) + 1
        if ok:
            row["last_success_at"] = timestamp
        _write(path, row)

    @contextmanager
    def _claim(self, job_id):
        with (self.directory / f"{job_id}.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    def _run(self, job_id, function, **kwargs):
        with self._claim(job_id) as claimed:
            if not claimed:
                return
            started = monotonic()
            path = self.directory / f"{job_id}.json"
            _write(path, {**_read(path), "last_started_at": now().isoformat()})
            error = None
            try:
                ok = function(**kwargs) is not False
            except Exception as exc:
                ok, error = False, type(exc).__name__
            self.report(job_id, ok, error)
            logger.log(logging.INFO if ok else logging.WARNING, "%s", json.dumps({
                "event": "source_refresh", "job": job_id, "outcome": "ok" if ok else "failed",
                "error": error, "duration_ms": round((monotonic() - started) * 1000),
            }))

    def track(self, job_id, function):
        return partial(self._run, job_id, function)

    def status(self):
        try:
            jobs = _read(self.directory / "jobs.json")
            rows = []
            for job_id, interval in jobs.items():
                if not JOB_ID.fullmatch(job_id) or type(interval) is not int or interval <= 0:
                    raise ValueError("Invalid source health configuration")
                row = _read(self.directory / f"{job_id}.json")
                last_success = row.get("last_success_at")
                if last_success and now() - datetime.fromisoformat(last_success) > timedelta(seconds=max(120, interval * 3)):
                    state = "stale"
                elif row.get("last_error"):
                    state = "failed"
                else:
                    state = "ok" if last_success else "starting"
                rows.append({**row, "job_id": job_id, "interval_seconds": interval, "state": state})
            return rows
        except (OSError, ValueError, TypeError, AttributeError):
            return [{"job_id": "archive-health", "state": "failed", "last_error": "archive_status_unavailable"}]
