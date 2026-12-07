"""Measure legacy and checkpointed import using local copies of real JSONL archives."""
import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter, process_time
import tracemalloc
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from backend.archive_ingest import BATCH_LINES, import_news
from backend.database.connection import postgres_engine
from backend.repositories.registry import engine
from backend.signal_inputs import news_records


def _sample(operation):
    tracemalloc.start()
    start, cpu = perf_counter(), process_time()
    try:
        value = operation()
        return value, {"wall_ms": (perf_counter() - start) * 1000,
                       "python_cpu_ms": (process_time() - cpu) * 1000,
                       "peak_python_bytes": tracemalloc.get_traced_memory()[1]}
    finally:
        tracemalloc.stop()


def _typical(samples):
    return {key: round(median(sample[key] for sample in samples), 3) for key in samples[0]}


def _copy_prefix(path, target):
    content = path.read_bytes()
    if not content.endswith(b"\n") or b"\n" not in content[:-1]:
        raise ValueError("Для замера требуются архивы из нескольких полных JSONL-строк")
    tail = content.rindex(b"\n", 0, len(content) - 1) + 1
    target.write_bytes(content[:tail])
    return content[tail:]


def measure(articles, results, polls):
    with TemporaryDirectory() as work:
        raw = Path(work) / "news.jsonl"
        parsed = Path(work) / "news-events.jsonl"
        ends = ((_copy_prefix(articles, raw), raw), (_copy_prefix(results, parsed), parsed))
        while True:
            batch = import_news(raw, parsed)
            if max(batch.article_rows, batch.result_rows) < BATCH_LINES:
                break

        def previous():
            return sum(1 for _ in news_records(raw, parsed))

        unchanged = _typical([_sample(lambda: import_news(raw, parsed))[1] for _ in range(polls)])
        for last_row, path in ends:
            with path.open("ab") as file:
                file.write(last_row)
        append, delta = _sample(lambda: import_news(raw, parsed))
        older = _typical([_sample(previous)[1] for _ in range(polls)])
        with engine.connect() as conn:
            storage = conn.scalar(text("""
                SELECT sum(pg_total_relation_size(c.oid)) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname=current_schema() AND c.relname IN
                      ('archive_input_cursor', 'archive_news_articles', 'archive_news_results')
            """))
        return {"archive_bytes": raw.stat().st_size + parsed.stat().st_size, "polls": polls,
                "previous": older, "unchanged": unchanged, "one_append": {**delta, **asdict(append)},
                "index_storage_bytes": int(storage)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--articles", type=Path, default=Path("data/processed/news.jsonl"))
    parser.add_argument("--results", type=Path, default=Path("data/processed/news-events.jsonl"))
    parser.add_argument("--polls", type=int, default=7)
    args = parser.parse_args()
    if args.polls < 1:
        parser.error("--polls must be positive")
    admin = postgres_engine()
    schema = f"archive_bench_{uuid4().hex}"
    old_options = os.environ.get("PGOPTIONS")
    with admin.begin() as conn:
        if conn.scalar(text("SELECT current_database()")) != "factscope_test":
            parser.error("benchmark requires the separate factscope_test database")
        conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    os.environ["PGOPTIONS"] = f"-csearch_path={schema}"
    try:
        command.upgrade(Config("alembic.ini"), "head")
        print(json.dumps(measure(args.articles, args.results, args.polls), ensure_ascii=False))
    finally:
        engine.dispose()
        if old_options is None:
            os.environ.pop("PGOPTIONS", None)
        else:
            os.environ["PGOPTIONS"] = old_options
        with admin.begin() as conn:
            conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
        admin.dispose()


if __name__ == "__main__":
    main()
