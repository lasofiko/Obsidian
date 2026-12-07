"""Публичные вакансии и сравнение полных срезов работодателя «Работа России»."""

import argparse
import fcntl
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests
from pydantic import ValidationError

from backend.models.contracts import RawDocument
from backend.models.event import Source
from collectors.news_sources import clean
from ml.entity_resolver import is_valid_inn

API = "https://opendata.trudvsem.ru/api/v1/vacancies"
PAGE_SIZE = 100
logger = logging.getLogger(__name__)


def vacancy_document(item: dict) -> RawDocument | None:
    job = item.get("vacancy", item)
    if not isinstance(job, dict) or not job.get("id") or not job.get("job-name"):
        return None
    employer = job.get("company")
    employer = employer if isinstance(employer, dict) else {}
    region = job.get("region")
    inn = str(employer.get("inn") or "")
    values = {
        "Вакансия": job["job-name"],
        "Работодатель": employer.get("name"),
        "ИНН работодателя": inn if is_valid_inn(inn) else None,
        "Регион": region.get("name") if isinstance(region, dict) else region,
        "Дата публикации": job.get("creation-date"),
        "Дата обновления": job.get("date_modify"),
        "Зарплата": job.get("salary"),
        "Занятость": job.get("employment"),
        "График": job.get("schedule"),
    }
    link = job.get("vac_url")
    parsed = urlsplit(link) if isinstance(link, str) else None
    url = link if parsed and parsed.scheme == "https" and parsed.hostname and not parsed.username else API
    text = "Опубликованная вакансия\n\n" + "\n".join(
        f"{label}: {clean(str(value))}" for label, value in values.items() if value is not None and value != ""
    )
    return RawDocument(document_id=f'trudvsem:vacancy:{job["id"]}',
                       source=Source(name="Работа России", url=url), text=text)


def _json(session, url, params):
    for attempt in range(2):
        try:
            with session.get(url, params=params, timeout=(8, 20)) as response:
                response.raise_for_status()
                return response.json()
        except requests.Timeout as exc:
            if attempt == 1:
                raise OSError(f"Работа России: сбой запроса ({type(exc).__name__})") from exc
        except (requests.RequestException, ValueError) as exc:
            raise OSError(f"Работа России: сбой запроса ({type(exc).__name__})") from exc


def collect_vacancies(session, *, inn=None, limit=None, max_pages=100, get_json=_json):
    url = f"{API}/company/inn/{inn}" if inn else API
    seen = set()
    total = None
    for offset in range(max_pages):
        size = min(PAGE_SIZE, limit) if limit is not None else PAGE_SIZE
        payload = get_json(session, url, {"offset": offset, "limit": size})
        if not isinstance(payload, dict) or str(payload.get("status")) != "200":
            raise OSError("Работа России: API не подтвердил успешный результат")
        results = payload.get("results")
        rows = results.get("vacancies") if isinstance(results, dict) else None
        if not isinstance(rows, list):
            raise OSError("Работа России: в ответе нет списка вакансий")
        meta = payload.get("meta")
        reported = meta.get("total") if isinstance(meta, dict) else None
        if limit is None and reported is not None:
            value = str(reported)
            if not value.isascii() or not value.isdecimal() or len(value) > 12:
                raise OSError("Работа России: некорректный счётчик вакансий")
            if total is not None and total != int(value):
                raise OSError("Работа России: счётчик изменился при сборе, неполный срез")
            total = int(value)
        previous_count = len(seen)
        for item in rows:
            if not isinstance(item, dict):
                raise OSError("Работа России: некорректная запись вакансии")
            job = item.get("vacancy", item)
            company = job.get("company") if isinstance(job, dict) else None
            if inn and (not isinstance(company, dict) or str(company.get("inn")) != inn):
                raise OSError("Работа России: выдача содержит запись без подтверждённого ИНН работодателя")
            document = vacancy_document(item)
            if document is None:
                raise OSError("Работа России: неполная запись вакансии")
            if document.document_id in seen:
                continue
            seen.add(document.document_id)
            yield document
            if limit is not None and len(seen) >= limit:
                return
        if len(rows) < size or total is not None and (offset + 1) * size >= total:
            if total is not None and len(seen) != total:
                raise OSError("Работа России: число вакансий расходится со счётчиком, неполный срез")
            return
        if len(seen) == previous_count:
            raise OSError("Работа России: API повторил страницу")
    raise OSError("Работа России: достигнут предел страниц; полного среза нет")


def _archive_revisions(path, documents):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as out:
        fcntl.flock(out, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out.seek(0)
        latest = {}
        line = b""
        for number, line in enumerate(out, 1):
            try:
                document = RawDocument.model_validate_json(line)
            except ValidationError:
                logger.warning("Повреждённая строка архива вакансий %d", number)
                continue
            latest[document.document_id] = document
        added = 0
        for document in documents:
            if latest.get(document.document_id) == document:
                continue
            if line and not line.endswith(b"\n"):
                out.write(b"\n")
            line = document.model_dump_json().encode("utf-8") + b"\n"
            out.write(line)
            latest[document.document_id] = document
            added += 1
        out.flush()
        os.fsync(out.fileno())
    return added


def compare_snapshots(previous, current):
    if previous["inn"] != current["inn"] or previous["date"] >= current["date"]:
        raise ValueError("Нужны два полных среза одного ИНН за разные дни")
    old, new = set(previous["vacancy_ids"]), set(current["vacancy_ids"])
    return {
        "inn": current["inn"], "from": previous["date"], "to": current["date"],
        "active_before": len(old), "active_after": len(new), "change": len(new) - len(old),
        "added": len(new - old), "removed": len(old - new),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inn")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--max-pages", type=int, default=100)
    parser.add_argument("--output", type=Path, default=Path("data/processed/vacancies.jsonl"))
    parser.add_argument("--snapshot", action="store_true", help="полный срез активных вакансий по --inn")
    args = parser.parse_args(argv)
    if (args.inn and not is_valid_inn(args.inn)) or (args.snapshot and not args.inn):
        parser.error("для среза укажи корректный --inn")
    if min(args.limit, args.max_pages) < 1:
        parser.error("limit и max-pages должны быть положительными")
    try:
        documents = []
        collection_error = None
        with requests.Session() as session:
            try:
                documents.extend(collect_vacancies(
                    session, inn=args.inn, limit=None if args.snapshot else args.limit, max_pages=args.max_pages,
                ))
            except OSError as exc:
                collection_error = exc
        added = _archive_revisions(args.output, documents)
        print(f"Получено вакансий: {len(documents)}; добавлено в файл: {added}")
        if collection_error is not None:
            raise collection_error
        if args.snapshot:
            path = args.output.with_name(f"{args.output.stem}-{args.inn}-snapshots.jsonl")
            current = {
                "inn": args.inn, "date": datetime.now(timezone.utc).date().isoformat(),
                "vacancy_ids": sorted(document.document_id for document in documents),
            }
            with path.open("a+", encoding="utf-8") as out:
                fcntl.flock(out, fcntl.LOCK_EX | fcntl.LOCK_NB)
                out.seek(0)
                history = [json.loads(line) for line in out]
                prior = next((item for item in reversed(history) if item["date"] < current["date"]), None)
                out.write(json.dumps(current, ensure_ascii=False) + "\n")
                out.flush()
                os.fsync(out.fileno())
            print(json.dumps(compare_snapshots(prior, current), ensure_ascii=False) if prior else "Сохранён базовый срез")
        return 0
    except (OSError, ValueError) as exc:
        print(exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
