"""Экономический фильтр V4 перед вызовом модели."""

import argparse
import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from backend.models.contracts import RawDocument

from ml.entity_resolver import normalize_text

MSP = re.compile(
    r"\bмсп\b|\bмал\w*\s+и\s+средн\w*\s+(?:бизнес|предприяти|предприниматель|компани)\w*|\b(?:мал\w*|средн\w*)\s+(?:бизнес|предприяти|предпринимательств|компани)\w*|\bмикропредприяти\w*|\bиндивидуальн\w*\s+предпринимател\w*|\bсубъект\w*\s+мсп\b"
)

RULES = [
    (
        "Бизнес / компании",
        2,
        r"\b(?:ооо|пао|зао|оао|инн|бизнес\w*|предпринимател\w*|компан(?:ия|ии|ию|ией|иею|ий|иям|иями|иях)|предприяти\w*|фирм\w*|работодател\w*|стартап\w*)\b",
    ),
    (
        "Экономика / рынки",
        2,
        r"\b(?:экономик\w*|инфляци\w*|ввп|дефляци\w*|безработиц\w*|ключев\w+\s+ставк\w*|валютн\w+\s+курс\w*|курс\w*\s+(?:рубл|доллар|евро)\w*|цен(?:а|ы|у|е|ой|ам|ами|ах|ник\w*|ов\w*)?|тариф\w*|спрос\w*|рынок|рынка|рынке|рынков)\b",
    ),
    (
        "Финансы / инвестиции",
        2,
        r"\b(?:кредит\w*|заем\w*|займ\w*|инвестици\w*|финансировани\w*|банковск\w*|банк(?:а|и|ов|ом|е|у)?|субсиди\w*|лизинг\w*|грант\w*|дивиденд\w*|облигаци\w*|выручк\w*|прибыл\w*|бюджет\w*|финансов\w*|долг\w*)\b",
    ),
    (
        "Производство / торговля",
        2,
        r"\b(?:производств\w*|промышлен\w*|завод\w*|цех\w*|строительств\w*|торговл\w*|продаж\w*|экспорт\w*|импорт\w*|маркетплейс\w*|поставк\w*|товарооборот\w*|логистик\w*)\b",
    ),
    (
        "Налоги / закупки / право",
        2,
        r"\b(?:налог\w*|ндс|банкротств\w*|тендер\w*|госзакуп\w*|закупк\w*|контракт\w*|арбитраж\w*|взыскан\w*|реорганизаци\w*|реструктуризаци\w*)\b",
    ),
    (
        "Работа / занятость",
        2,
        r"\b(?:ваканси\w*|трудоустройств\w*|зарплат\w*|заработн\w+\s+плат\w*|рын\w+\s+труд\w*|рабоч\w+\s+мест\w*|занятост\w*)\b",
    ),
    (
        "Деловые действия",
        0,
        r"\b(?:запуск\w*|запуст\w*|открыти\w*|открыл\w*|расшир\w*|модернизаци\w*|подпис\w*|заключ\w*)\b",
    ),
    (
        "Посторонняя тема в заголовке",
        0,
        r"\b(?:футбол\w*|хокке\w*|теннис\w*|матч\w*|голкипер\w*|снегопад\w*|погод\w*|землетрясен\w*|актер\w*|кинофильм\w*|археолог\w*|обстрел\w*)\b",
    ),
]

def score_news(title, body, threshold=2):
    title = normalize_text(title)
    body = normalize_text(body)
    text = title + "\n" + body
    hits = []
    msp = MSP.search(text)
    if msp:
        hits.append(
            {
                "group": "Явное МСП (автопропуск)",
                "weight": 0,
                "match": msp.group(),
            }
        )
    for label, weight, pattern in RULES:
        match = re.search(
            pattern, title if label.startswith("Посторонняя") else text
        )
        if match:
            hits.append(
                {"group": label, "weight": weight, "match": match.group()}
            )
    # Посторонняя тема не отменяет реальный экономический признак.
    # При стандартном пороге 2 достаточно одной экономической группы.
    economic = sum(h["weight"] for h in hits if h["weight"] == 2)
    send = bool(msp) or (economic > 0 and economic >= threshold)
    reason = (
        "явное упоминание МСП — автопропуск"
        if msp
        else (
            "есть экономические признаки"
            if send
            else (
                "нет экономических признаков"
                if not economic
                else "экономический балл ниже порога"
            )
        )
    )
    return {
        "score": economic,
        "auto_msp": bool(msp),
        "send_to_llm": send,
        "reason": reason,
        "hits": hits,
    }


def export_selection(source, selected, report, threshold):
    seen = set()
    forwarded = 0
    for line in source:
        if not line.endswith("\n"):
            break
        document = RawDocument.model_validate_json(line)
        if document.document_id in seen:
            continue
        seen.add(document.document_id)
        title, _, body = document.text.partition("\n\n")
        relevance = score_news(title, body, threshold=threshold)
        details = {"document_id": document.document_id, "source": document.source.model_dump(mode="json"),
                   "threshold": threshold, **relevance}
        report.write(json.dumps(details, ensure_ascii=False) + "\n")
        if relevance["send_to_llm"]:
            selected.write(document.model_dump_json() + "\n")
            forwarded += 1
    return len(seen), forwarded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("data/processed/news.jsonl"))
    parser.add_argument("--output", type=Path, default=Path("data/processed/news-selected.jsonl"))
    parser.add_argument("--report", type=Path, default=Path("data/processed/news-relevance.jsonl"))
    parser.add_argument("--min-score", type=int, default=2)
    args = parser.parse_args(argv)
    if len({path.resolve() for path in (args.input, args.output, args.report)}) != 3 or args.min_score < 1:
        parser.error("файлы должны различаться, min-score >= 1")
    temporary = []
    try:
        with args.input.open(encoding="utf-8") as source:
            for path in (args.output, args.report):
                path.parent.mkdir(parents=True, exist_ok=True)
            with (
                NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.output.parent, delete=False) as selected,
                NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.report.parent, delete=False) as report,
            ):
                temporary.extend((Path(selected.name), Path(report.name)))
                count, forwarded = export_selection(source, selected, report, args.min_score)
        temporary[0].replace(args.output)
        temporary[1].replace(args.report)
        print(f"Всего: {count}; отобрано: {forwarded}; отсеяно: {count - forwarded}")
        return 0
    except (OSError, ValueError) as exc:
        print(f"Ошибка фильтра: {exc}")
        return 1
    finally:
        for path in temporary:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
