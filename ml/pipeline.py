"""Автоматический сбор новостей и вакансий с извлечением событий из новостей."""

import argparse
import logging
import time
from pathlib import Path

from collectors import news, vacancies
from ml import news_filter, news_parser, news_verification
from ml.entity_resolver import is_valid_inn
from ml.llm_adapter import ClassificationError


def _verify_news(data_dir):
    try:
        news_verification.verify_pending_tenders(data_dir)
    except (OSError, ValueError) as exc:
        logging.error("Перепроверка новостей: %s", exc)
        return 1
    return 0


def _follow_news(args, collect):
    """Keep collecting on schedule while draining ready model work between polls."""
    collect_at = analyze_at = 0.0
    while True:
        collected = time.monotonic() >= collect_at
        if collected:
            collect()
            collect_at = time.monotonic() + args.interval
        if collected or time.monotonic() >= analyze_at:
            try:
                report = news_parser.run_news_batch(
                    args.data_dir / "news.jsonl", args.data_dir / "news-events.jsonl",
                    limit=args.limit or 20,
                )
            except (OSError, ValueError, ClassificationError) as exc:
                logging.error("Обработчик новостей: %s", exc)
                analyze_at = collect_at
                if collected:
                    _verify_news(args.data_dir)
            else:
                if collected:
                    _verify_news(args.data_dir)
                if report.has_ready:
                    analyze_at = 0.0
                    continue
                analyze_at = collect_at
                if report.retry_at is not None:
                    retry_delay = report.retry_at - time.time()
                    if retry_delay > 0:
                        analyze_at = time.monotonic() + retry_delay
        delay = min(collect_at, analyze_at) - time.monotonic()
        if delay > 0:
            time.sleep(delay)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data/processed"))
    parser.add_argument("--source", action="append", choices=news.SOURCES, help="по умолчанию все новостные источники")
    parser.add_argument("--interval", type=int, default=0, help="пауза между сборами источников, 0 — один проход")
    parser.add_argument("--limit", type=int, help="предел новых статей для модели за один проход")
    parser.add_argument("--vacancy-limit", type=int, default=100, help="сколько вакансий собрать за один проход")
    parser.add_argument("--vacancy-inn", help="снимать все вакансии этого работодателя и сравнивать с предыдущим днём")
    parser.add_argument("--collect-only", action="store_true", help="сбор и фильтр V4 без вызова модели")
    args = parser.parse_args(argv)
    if args.interval < 0 or args.vacancy_limit < 1 or (args.limit is not None and args.limit < 1):
        parser.error("interval >= 0, limit и vacancy-limit >= 1")
    if args.vacancy_inn and not is_valid_inn(args.vacancy_inn):
        parser.error("vacancy-inn должен быть корректным ИНН")

    articles = str(args.data_dir / "news.jsonl")
    news_args = ["--output", articles]
    for source in args.source or ():
        news_args.extend(("--source", source))
    vacancy_args = ["--output", str(args.data_dir / "vacancies.jsonl"), "--limit", str(args.vacancy_limit)]
    if args.vacancy_inn:
        vacancy_args.extend(("--inn", args.vacancy_inn, "--snapshot"))
    if args.collect_only:
        analysis = news_filter.main
        analysis_args = [
            "--input", articles, "--output", str(args.data_dir / "news-selected.jsonl"),
            "--report", str(args.data_dir / "news-relevance.jsonl"),
        ]
    else:
        analysis = news_parser.main
        analysis_args = ["--input", articles, "--output", str(args.data_dir / "news-events.jsonl")]
        if args.limit is not None:
            analysis_args.extend(("--limit", str(args.limit)))

    def collect():
        return [news.main(news_args), vacancies.main(vacancy_args)]

    try:
        if args.interval and not args.collect_only:
            _follow_news(args, collect)
        while True:
            results = [*collect(), analysis(analysis_args)]
            if not args.collect_only:
                results.append(_verify_news(args.data_dir))
            if not args.interval:
                return int(any(results))
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
