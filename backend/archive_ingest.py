"""Import bounded JSONL deltas together with their PostgreSQL checkpoints."""
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import text

from backend.models.contracts import RawDocument
from backend.repositories.documents import save_raw_batch
from backend.repositories.registry import engine
from backend.signal_inputs import records_for_news
from ml.news_parser import NewsResult
from shared.contracts import RawRecord

logger = logging.getLogger(__name__)
BATCH_LINES = 500
ANCHOR_SIZE = 128


@dataclass
class ImportReport:
    article_rows: int = 0
    result_rows: int = 0
    invalid_rows: int = 0
    bytes_read: int = 0
    queued: int = 0


class ArchiveTail:
    def __init__(self, conn, stream, scope, kind, report):
        self.conn = conn
        self.stream = stream
        self.scope = scope
        self.kind = kind
        self.report = report
        self.stat = os.fstat(stream.fileno())
        self.prior = conn.execute(text("""
            SELECT * FROM archive_input_cursor WHERE scope=:scope AND stream=:kind
        """), {"scope": scope, "kind": kind}).mappings().one_or_none()
        self.reset = bool(self.prior and not self._can_resume())
        self.offset = 0 if self.reset or not self.prior else self.prior["byte_offset"]
        self.line_number = 0 if self.reset or not self.prior else self.prior["line_number"]

    def _anchor(self, offset):
        self.stream.seek(max(0, offset - ANCHOR_SIZE))
        return self.stream.read(min(offset, ANCHOR_SIZE))

    def _can_resume(self):
        old = self.prior
        if (self.stat.st_dev, self.stat.st_ino) != (old["device"], old["inode"]):
            return False
        if self.stat.st_size < old["file_size"]:
            return False
        if self.stat.st_mtime_ns == old["modified_ns"]:
            return True
        if self.stat.st_size == old["file_size"]:
            return False
        return self._anchor(old["byte_offset"]) == old["anchor"]

    def rows(self, model, limit):
        self.stream.seek(self.offset)
        for _ in range(limit):
            remaining = self.stat.st_size - self.offset
            if remaining <= 0:
                break
            line = self.stream.readline(remaining)
            self.report.bytes_read += len(line)
            if not line.endswith(b"\n"):
                break
            row_offset = self.offset
            self.offset += len(line)
            self.line_number += 1
            if self.kind == "article":
                self.report.article_rows += 1
            else:
                self.report.result_rows += 1
            if line.strip():
                try:
                    row = model.model_validate_json(line)
                except ValidationError:
                    self.report.invalid_rows += 1
                    logger.warning("Некорректная запись архива %s, строка %d", self.kind, self.line_number)
                else:
                    yield row_offset, row

    def checkpoint(self):
        values = {
            "scope": self.scope, "kind": self.kind, "device": self.stat.st_dev, "inode": self.stat.st_ino,
            "size": self.stat.st_size, "modified": self.stat.st_mtime_ns,
            "offset": self.offset, "line": self.line_number,
        }
        if (not self.reset and self.prior and self.offset == self.prior["byte_offset"]
                and self.stat.st_size == self.prior["file_size"]
                and self.stat.st_mtime_ns == self.prior["modified_ns"]):
            return
        values["anchor"] = self._anchor(self.offset)
        self.conn.execute(text("""
            INSERT INTO archive_input_cursor VALUES (:scope, :kind, :device, :inode, :size,
                :modified, :offset, :line, :anchor)
            ON CONFLICT(scope, stream) DO UPDATE SET device=excluded.device, inode=excluded.inode,
                file_size=excluded.file_size, modified_ns=excluded.modified_ns, byte_offset=excluded.byte_offset,
                line_number=excluded.line_number, anchor=excluded.anchor
        """), values)


def _scope(*paths):
    return hashlib.sha256(json.dumps([os.path.abspath(path) for path in paths]).encode()).hexdigest()


def _lock(conn, scope):
    conn.execute(text("SELECT pg_advisory_xact_lock(6247983, hashtext(:scope))"), {"scope": scope})


def _index_articles(conn, articles, limit):
    if articles.reset:
        conn.execute(text("DELETE FROM archive_news_articles WHERE scope=:scope"), {"scope": articles.scope})
    # Last complete occurrence of a document ID is its current revision.
    changed = {}
    for offset, article in articles.rows(RawDocument, limit):
        changed[article.document_id] = dict(scope=articles.scope, document=article.document_id,
                                            offset=offset, name=article.source.name, url=str(article.source.url))
    if changed:
        conn.execute(text("""
            INSERT INTO archive_news_articles VALUES (:scope, :document, :offset, :name, :url)
            ON CONFLICT(scope, document_id) DO UPDATE SET byte_offset=excluded.byte_offset,
                source_name=excluded.source_name, source_url=excluded.source_url
        """), list(changed.values()))
        conn.execute(text("""
            UPDATE archive_news_results r SET ready=true
            FROM archive_news_articles a
            WHERE r.scope=:scope AND r.document_id=ANY(:ids) AND a.scope=r.scope AND a.document_id=r.document_id
              AND a.source_name=r.source_name AND a.source_url=r.source_url
        """), {"scope": articles.scope, "ids": list(changed)})


def _index_results(conn, results, limit):
    records = []
    for _, result in results.rows(NewsResult, limit):
        if not result.events or not result.source.name.strip():
            continue
        payload = result.model_dump_json()
        records.append(dict(scope=results.scope, document=result.document_id,
                            name=result.source.name, url=str(result.source.url), payload=payload,
                            digest=hashlib.sha256(payload.encode()).hexdigest()))
    if records:
        conn.execute(text("""
            INSERT INTO archive_news_results(scope, digest, document_id, source_name, source_url, payload, ready)
            VALUES (:scope, :digest, :document, :name, :url, CAST(:payload AS jsonb), EXISTS (
                SELECT FROM archive_news_articles WHERE scope=:scope AND document_id=:document
                    AND source_name=:name AND source_url=:url
            ))
            ON CONFLICT(scope, digest) DO NOTHING
        """), records)


def _queue_ready(conn, articles, limit):
    ready = conn.execute(text("""
        SELECT r.digest, r.payload::text, a.byte_offset
        FROM archive_news_results r JOIN archive_news_articles a
           ON a.scope=r.scope AND a.document_id=r.document_id
           AND a.source_name=r.source_name AND a.source_url=r.source_url
        WHERE r.scope=:scope AND r.ready
        ORDER BY r.id LIMIT :limit
    """), {"scope": articles.scope, "limit": limit}).all()
    queued = 0
    for digest, payload, offset in ready:
        articles.stream.seek(offset)
        line = articles.stream.readline()
        articles.report.bytes_read += len(line)
        result = NewsResult.model_validate_json(payload)
        article = RawDocument.model_validate_json(line)
        if article.document_id != result.document_id or article.source != result.source:
            raise OSError("Индекс исходных статей изменился во время импорта")
        if not result.content_digest or hashlib.sha256(article.text.encode()).hexdigest() == result.content_digest:
            queued += save_raw_batch(conn, records_for_news(article, result))
    if ready:
        conn.execute(text("UPDATE archive_news_results SET ready=false WHERE scope=:scope AND digest=ANY(:ids)"),
                     {"scope": articles.scope, "ids": [row.digest for row in ready]})
    return queued


def import_news(raw_path: Path, result_path: Path, *, limit=BATCH_LINES):
    scope = _scope(raw_path, result_path)
    report = ImportReport()
    with engine.begin() as conn:
        _lock(conn, scope)
        # A visible model result can only cite an article already written by the collector.
        with Path(result_path).open("rb") as result_file, Path(raw_path).open("rb") as raw_file:
            results = ArchiveTail(conn, result_file, scope, "result", report)
            articles = ArchiveTail(conn, raw_file, scope, "article", report)
            _index_articles(conn, articles, limit)
            _index_results(conn, results, limit)
            report.queued = _queue_ready(conn, articles, limit)
            articles.checkpoint()
            results.checkpoint()
    return report


def import_official(path: Path, *, limit=BATCH_LINES):
    scope = _scope(path)
    report = ImportReport()
    with engine.begin() as conn:
        _lock(conn, scope)
        with Path(path).open("rb") as stream:
            tail = ArchiveTail(conn, stream, scope, "official", report)
            records = []
            for _, row in tail.rows(RawRecord, limit):
                if row.metadata.get("document_type") == "structured_signal":
                    records.append(row)
                else:
                    report.invalid_rows += 1
                    logger.warning("Ожидается запись structured_signal, строка %d", tail.line_number)
            report.queued = save_raw_batch(conn, records)
            tail.checkpoint()
    return report
