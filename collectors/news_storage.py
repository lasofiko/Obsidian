"""Локальное состояние записей raw_news в JSONL."""

import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from backend.models.contracts import RawDocument


class RawNews(RawDocument):
    status: Literal["new", "parsed"] = "new"


@contextmanager
def news_lock(path: Path, *, blocking: bool = False):
    with path.open("a") as lock:
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(lock, flags)
        yield


def update_news_statuses(path: Path, parsed_ids: set[str]) -> None:
    """Записывает статусы после фиксации результатов, сохраняя добавленные сборщиком строки."""
    lock_path = path.with_name(path.name + ".lock")
    temporary = None
    with news_lock(lock_path, blocking=True):
        try:
            with path.open(encoding="utf-8") as source, NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False,
            ) as output:
                temporary = Path(output.name)
                os.fchmod(output.fileno(), os.fstat(source.fileno()).st_mode & 0o777)
                changed = False
                for line in source:
                    if line.endswith("\n"):
                        row = json.loads(line)
                        article = RawNews.model_validate(row)
                        status = "parsed" if article.document_id in parsed_ids else article.status
                        if row.get("status") != status:
                            row["status"] = status
                            line = json.dumps(row, ensure_ascii=False) + "\n"
                            changed = True
                    output.write(line)
                if changed:
                    output.flush()
                    os.fsync(output.fileno())
            if changed:
                temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
