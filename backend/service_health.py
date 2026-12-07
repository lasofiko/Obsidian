"""Local scheduler readiness; no calls to external collectors or model gateways."""
import os
from pathlib import Path
import sys


def _path(service):
    if service not in ("worker", "sources"):
        raise ValueError("Unknown scheduler")
    return Path(os.getenv("FACTSCOPE_READY_DIR", "/tmp")) / f"factscope-{service}.ready"


def clear_ready(service):
    _path(service).unlink(missing_ok=True)


def mark_ready(service):
    _path(service).write_text(str(os.getpid()), encoding="utf-8")


def is_ready(service):
    try:
        pid = int(_path(service).read_text(encoding="utf-8"))
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    return True


def main(service):
    if not is_ready(service):
        return 1
    if service == "worker":
        from backend.database.connection import postgres_engine

        engine = postgres_engine()
        try:
            from backend.pipeline_monitor import worker_current

            with engine.connect() as conn:
                if not worker_current(conn):
                    return 1
        except Exception:
            # Never include credentials or connection strings in health output.
            return 1
        finally:
            engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]) if len(sys.argv) == 2 else 1)
