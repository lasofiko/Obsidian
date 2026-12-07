from sqlalchemy import text

from tests.test_backend import isolated_db  # noqa: F401
from tests.test_news_inputs import SOURCE, _article, _result, _row


def archive_pair(tmp_path):
    return tmp_path / "news.jsonl", tmp_path / "news-events.jsonl"


def test_append_only_import_resumes_after_partial_row(isolated_db, tmp_path):
    from backend.archive_ingest import import_news
    from backend.repositories.registry import engine

    raw, result = archive_pair(tmp_path)
    raw.write_bytes(_article("first") + _article("second").rstrip(b"\n"))
    result.write_bytes(_result("first") + _result("second"))
    first = import_news(raw, result)
    assert (first.article_rows, first.result_rows, first.queued) == (1, 2, 1)
    unchanged = import_news(raw, result)
    assert (unchanged.article_rows, unchanged.result_rows, unchanged.queued) == (0, 0, 0)
    with raw.open("ab") as stream:
        stream.write(b"\n")
    second = import_news(raw, result)
    assert (second.article_rows, second.result_rows, second.queued) == (1, 0, 1)
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM raw_records")) == 2


def test_replaced_archive_rescans_and_uses_updated_article(isolated_db, tmp_path):
    from backend.archive_ingest import import_news

    raw, result = archive_pair(tmp_path)
    raw.write_bytes(_article("first"))
    result.write_bytes(_result("first"))
    assert import_news(raw, result).queued == 1
    replacement = tmp_path / "replacement"
    replacement.write_bytes(_article("first", text="Исправленный оригинал"))
    replacement.replace(raw)
    report = import_news(raw, result)
    assert (report.article_rows, report.result_rows, report.queued) == (1, 0, 1)
    assert import_news(raw, result).queued == 0


def test_official_checkpoint_commits_with_queue_rows(isolated_db, tmp_path, monkeypatch):
    from backend import archive_ingest
    from backend.repositories.registry import engine
    import pytest

    source = tmp_path / "official.jsonl"
    row = _row(source=SOURCE["name"], source_url=SOURCE["url"], source_record_id="first",
               text="Исходный документ", metadata={"document_type": "structured_signal"})
    source.write_bytes(b"{invalid}\n" + row)
    save = archive_ingest.save_raw_batch

    def fail(conn, records):
        save(conn, records)
        raise RuntimeError("interrupted before checkpoint commit")

    monkeypatch.setattr(archive_ingest, "save_raw_batch", fail)
    with pytest.raises(RuntimeError):
        archive_ingest.import_official(source)
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM raw_records")) == 0
    monkeypatch.setattr(archive_ingest, "save_raw_batch", save)
    report = archive_ingest.import_official(source)
    assert (report.result_rows, report.invalid_rows, report.queued) == (2, 1, 1)
    assert archive_ingest.import_official(source).result_rows == 0


def test_news_result_is_bound_to_matching_article_revision(isolated_db, tmp_path):
    from hashlib import sha256

    from backend.archive_ingest import import_news
    from tests.test_news_inputs import QUOTE

    raw, result = archive_pair(tmp_path)
    corrected = QUOTE + "\nУточнение источника."
    raw.write_bytes(_article("first", text=corrected))
    result.write_bytes(_result("first", content_digest=sha256(QUOTE.encode()).hexdigest()))
    assert import_news(raw, result).queued == 0
    with result.open("ab") as stream:
        stream.write(_result("first", content_digest=sha256(corrected.encode()).hexdigest()))
    assert import_news(raw, result).queued == 1
