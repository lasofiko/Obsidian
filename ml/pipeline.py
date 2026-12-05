"""Автоматический сбор новостей и вакансий с извлечением событий из новостей."""

import argparse
import time
from pathlib import Path

from collectors import news, vacancies
from ml import news_filter, news_parser
from ml.entity_resolver import is_valid_inn


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data/processed"))
    parser.add_argument("--source", action="append", choices=news.SOURCES, help="по умолчанию все новостные источники")
    parser.add_argument("--interval", type=int, default=0, help="секунды между проходами, 0 — один проход")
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

    try:
        while True:
            results = [news.main(news_args), vacancies.main(vacancy_args), analysis(analysis_args)]
            if not args.interval:
                return int(any(results))
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
