"""Rebuildable local index for incremental scheduled news processing."""
from hashlib import sha256
import json
import logging
import os

from pydantic import ValidationError

from collectors.news_storage import RawNews

logger = logging.getLogger(__name__)
ANCHOR_SIZE = 128

SCHEMA = """
CREATE TABLE IF NOT EXISTS cursor (stream TEXT PRIMARY KEY, checkpoint TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS article (
    document_id TEXT PRIMARY KEY, offset INTEGER NOT NULL, raw_parsed INTEGER NOT NULL,
    parsed INTEGER NOT NULL, digest TEXT NOT NULL,
    source_name TEXT NOT NULL, source_url TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS article_pending ON article(offset) WHERE NOT parsed;
CREATE TABLE IF NOT EXISTS result (
    document_id TEXT PRIMARY KEY, revision TEXT, digest TEXT, payload BLOB,
    source_name TEXT NOT NULL, source_url TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS result_content ON result(revision, digest) WHERE digest IS NOT NULL;
"""


def _anchor(stream, offset):
    stream.seek(max(0, offset - ANCHOR_SIZE))
    return stream.read(min(offset, ANCHOR_SIZE)).hex()


class NewsArchiveIndex:
    def __init__(self, conn, result_model):
        self.conn = conn
        self.result_model = result_model
        self.generated = {}
        self.conn.executescript(SCHEMA)

    def sync(self, article_stream, result_stream):
        self._sync_stream(article_stream, "article", RawNews, self._record_article)
        self._sync_stream(result_stream, "result", self.result_model, self._record_result)

    def _sync_stream(self, stream, kind, model, record):
        current = os.fstat(stream.fileno())
        old = self.conn.execute("SELECT checkpoint FROM cursor WHERE stream=?", (kind,)).fetchone()
        offset = number = 0
        if old:
            prior = json.loads(old[0])
            same_file = (current.st_dev, current.st_ino) == (prior["device"], prior["inode"])
            unchanged = current.st_size == prior["size"] and current.st_mtime_ns == prior["modified"]
            if same_file and unchanged:
                return
            appended = current.st_size > prior["size"] and _anchor(stream, prior["offset"]) == prior["anchor"]
            if same_file and appended:
                offset, number = prior["offset"], prior["number"]
            elif kind == "article":
                self.conn.execute("DELETE FROM article")
            else:
                self.conn.execute("DELETE FROM result")
                self.conn.execute("UPDATE article SET parsed=raw_parsed WHERE parsed<>raw_parsed")
        stream.seek(offset)
        while offset < current.st_size:
            line = stream.readline(current.st_size - offset)
            if not line.endswith(b"\n"):
                break
            number += 1
            if line.strip():
                try:
                    row = model.model_validate_json(line)
                except ValidationError:
                    logger.warning("Повреждённая строка архива %s, номер %d", kind, number)
                else:
                    record(row, offset)
            offset += len(line)
        checkpoint = dict(device=current.st_dev, inode=current.st_ino, size=current.st_size,
                          modified=current.st_mtime_ns, offset=offset, number=number, anchor=_anchor(stream, offset))
        self.conn.execute("INSERT OR REPLACE INTO cursor VALUES (?, ?)", (kind, json.dumps(checkpoint)))

    def _record_article(self, row, offset):
        raw_parsed = row.status == "parsed"
        digest = sha256(row.text.encode()).hexdigest()
        source = (row.source.name, str(row.source.url))
        known = self.conn.execute("SELECT digest, source_name, source_url FROM result WHERE document_id=?",
                                  (row.document_id,)).fetchone()
        parsed = known == (digest, *source) if known else raw_parsed
        self.conn.execute("""
            INSERT INTO article VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(document_id) DO UPDATE SET offset=excluded.offset, raw_parsed=excluded.raw_parsed,
                parsed=excluded.parsed, digest=excluded.digest, source_name=excluded.source_name,
                source_url=excluded.source_url
            WHERE (article.digest, article.source_name, article.source_url)
               <> (excluded.digest, excluded.source_name, excluded.source_url)
        """, (row.document_id, offset, raw_parsed, parsed, digest, *source))

    def _record_result(self, row, _offset):
        source = (row.source.name, str(row.source.url))
        digest = row.content_digest
        if digest is None:
            current = self.conn.execute("""
                SELECT digest FROM article WHERE document_id=? AND source_name=? AND source_url=?
            """, (row.document_id, *source)).fetchone()
            digest = current[0] if current else None
        payload = row.model_dump_json() if row.status in {"extracted", "no_events"} and row.content_digest else None
        self.conn.execute("INSERT OR REPLACE INTO result VALUES (?, ?, ?, ?, ?, ?)",
                          (row.document_id, row.extraction_revision, digest, payload, *source))
        self.conn.execute("""
            UPDATE article SET parsed=1 WHERE document_id=? AND NOT parsed AND digest=?
              AND source_name=? AND source_url=?
        """, (row.document_id, digest, *source))

    def pending_lines(self, stream):
        for (offset,) in self.conn.execute("SELECT offset FROM article WHERE NOT parsed ORDER BY offset"):
            stream.seek(offset)
            yield stream.readline()

    def get(self, key):
        if key in self.generated:
            return self.generated[key]
        cached = self.conn.execute("SELECT payload FROM result WHERE revision=? AND digest=? AND payload IS NOT NULL LIMIT 1", key).fetchone()
        return self.result_model.model_validate_json(cached[0]) if cached else None

    def __setitem__(self, key, result):
        self.generated[key] = result
