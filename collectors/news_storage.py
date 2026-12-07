"""Локальное состояние записей raw_news в JSONL."""

import fcntl
import json
import logging
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import ValidationError

from backend.models.contracts import RawDocument


logger = logging.getLogger(__name__)


class RawNews(RawDocument):
    status: Literal["new", "parsed"] = "new"


def archive_rows(stream, model, *, complete_only=True):
    for number, line in enumerate(stream, 1):
        newline = b"\n" if isinstance(line, bytes) else "\n"
        if complete_only and not line.endswith(newline):
            break
        if not line.strip():
            continue
        try:
            yield model.model_validate_json(line)
        except (ValidationError, UnicodeError):
            logger.warning("Повреждённая строка архива %s, номер %d", model.__name__, number)


def prepare_archive_append(stream):
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    if size:
        stream.seek(size - 1)
        if stream.read(1) != "\n":
            stream.write("\n")
            stream.flush()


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
            with path.open(encoding="utf-8", errors="surrogateescape") as source, NamedTemporaryFile(
                mode="w", encoding="utf-8", errors="surrogateescape", dir=path.parent, delete=False,
            ) as output:
                temporary = Path(output.name)
                os.fchmod(output.fileno(), os.fstat(source.fileno()).st_mode & 0o777)
                changed = False
                for line in source:
                    if line.endswith("\n"):
                        try:
                            row = json.loads(line)
                            article = RawNews.model_validate(row)
                        except (ValueError, UnicodeError):
                            output.write(line)
                            continue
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
