"""Collect Moscow innovation-cluster selections and amendments from official cards."""

import hashlib
import json
import re
from collections.abc import Iterable, Iterator
from datetime import date, datetime
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

from collectors.tenders import MAX_DOWNLOAD_BYTES, _pdf_text
from shared.contracts import RawRecord


ORIGIN = "https://www.mos.ru"
DOCUMENTS_API = f"{ORIGIN}/api/documents/v2/frontend/json/ru/documents"
INSTITUTION_ID = 9238090
SOURCE = "Департамент предпринимательства и инновационного развития города Москвы"
MOSCOW = ZoneInfo("Europe/Moscow")
MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
    "сентября", "октября", "ноября", "декабря",
)
NUMBER = r"П-[0-9]{2}-[0-9]{2}-[0-9]+/[0-9]{2}"
CARD_HEADER = re.compile(
    rf"\A\s*приказ\s+департамента\s+от\s+(?P<day>[0-9]{{1,2}})\s+"
    rf"(?P<month>{'|'.join(MONTHS)})\s+(?P<year>[0-9]{{4}})\s*г\.\s*№\s*(?P<number>{NUMBER})\b",
    re.I,
)
SELECTION_TITLE = re.compile(
    r"\bо\s+проведении\s+отбора\s+в\s+[0-9]{4}\s+году\s+получателей\s+грантов\s+из\s+бюджета"
    r"\s+города\s+москвы\s+среди\s+участников\s+инновационного\s+кластера\b",
    re.I,
)
AMENDMENT_TITLE = re.compile(r"\bо\s+(?:внесении\s+изменений|признании\s+утративш\w+\s+силу|отмене)\b", re.I)
ORDER_REFERENCE = re.compile(rf"№\s*({NUMBER})\b", re.I)
MAX_CARD_BYTES = 8 * 1024 * 1024


def order_reference(title: str) -> tuple[str, date]:
    match = CARD_HEADER.match(title)
    if not match:
        raise ValueError("В заголовке карточки отсутствуют номер и дата приказа")
    signed_on = date(int(match["year"]), MONTHS.index(match["month"].casefold()) + 1, int(match["day"]))
    return match["number"].upper(), signed_on


def amendment_targets(title: str) -> tuple[str, ...]:
    if not AMENDMENT_TITLE.search(title):
        return ()
    number, _ = order_reference(title)
    return tuple(dict.fromkeys(target.upper() for target in ORDER_REFERENCE.findall(title) if target.upper() != number))


def _official_url(url: str) -> bool:
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.hostname in ("mos.ru", "www.mos.ru")
            and not parts.username and not parts.password and parts.port in (None, 443))


class _OfficialRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _official_url(newurl):
            raise OSError("Перенаправление за пределы официального портала Москвы")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url: str, max_bytes: int) -> bytes:
    if not _official_url(url):
        raise OSError("Адрес документа вне официального портала Москвы")
    request = Request(url, headers={"User-Agent": "FactScope/1.0"})
    with build_opener(_OfficialRedirects()).open(request, timeout=20) as response:
        payload = response.read(max_bytes + 1)
    if len(payload) > max_bytes:
        raise OSError("Ответ официального источника превышает допустимый размер")
    return payload


def _read_json(url: str) -> tuple[dict, str]:
    payload = _download(url, MAX_CARD_BYTES)
    try:
        content = json.loads(payload)
    except (ValueError, UnicodeError) as exc:
        raise OSError("Официальный источник вернул ответ без JSON") from exc
    if not isinstance(content, dict):
        raise OSError("Неизвестный формат ответа официального источника")
    return content, hashlib.sha256(payload).hexdigest()


def _document_cards(pages: int) -> Iterator[dict]:
    for page in range(1, pages + 1):
        params = urlencode({
            "filter": json.dumps({"institution_id": INSTITUTION_ID}),
            "sort": "-date_published", "page": page, "per-page": 50,
        })
        content, _ = _read_json(f"{DOCUMENTS_API}?{params}")
        items = content.get("items")
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise OSError("Официальная лента не содержит список документов")
        yield from items
        if not items or not content.get("_links", {}).get("next"):
            break


def _read_record(card_id: int, expected_title: str, kind: str) -> RawRecord:
    card_url = f"{DOCUMENTS_API}/{card_id}?expand=attachments"
    card, card_sha = _read_json(card_url)
    if card.get("id") != card_id or card.get("institution_id") != INSTITUTION_ID or card.get("title") != expected_title:
        raise OSError("Карточка приказа не соответствует официальной ленте")
    try:
        number, order_date = order_reference(expected_title)
        if number != card["number"].removeprefix("№").strip().upper():
            raise ValueError("Номер приказа в заголовке и реквизитах различается")
        published = datetime.fromisoformat(card["date_published"])
        published = published.astimezone(MOSCOW) if published.tzinfo else published.replace(tzinfo=MOSCOW)
        attachment, = [
            item["url"] for item in card["attachments"]
            if item.get("name", "").strip() == expected_title.strip() and item["url"].casefold().endswith(".pdf")
        ]
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise OSError("Официальная карточка не связывает реквизиты с единственным PDF приказа") from exc
    if order_date > published.date():
        raise OSError("Дата приказа позже даты публикации")
    pdf_url = urljoin(ORIGIN, attachment)
    pdf = _download(pdf_url, MAX_DOWNLOAD_BYTES)
    text = _pdf_text(pdf, pdf_url).strip()
    title = expected_title.strip()
    return RawRecord(
        source=SOURCE,
        source_url=pdf_url,
        source_record_id=f"mos:order:{card_id}",
        title=title,
        published_at=published,
        text=text,
        metadata={
            "document_type": "support_program",
            "support_program": {
                "kind": kind, "card_id": card_id, "institution_id": INSTITUTION_ID,
                "number": number, "order_date": order_date.isoformat(), "title": title,
                "card_url": card_url, "attachment_url": pdf_url,
                "applies_to": list(amendment_targets(expected_title)) if kind == "amendment" else [],
            },
            "provenance": {
                "method": "mos.ru public document card + native PDF text layer",
                "card_sha256": card_sha, "pdf_sha256": hashlib.sha256(pdf).hexdigest(),
                "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            },
        },
    )


def collect_support_programs(*, pages: int = 3, tracked_orders: Iterable[str] = ()) -> Iterator[RawRecord]:
    """Scan recent official cards and fetch originals of selections and their amendments."""
    if not 1 <= pages <= 20:
        raise ValueError("Количество страниц ленты должно быть от 1 до 20")
    selections = {}
    amendments = {}
    targets = set(tracked_orders)
    for item in _document_cards(pages):
        card_id, title = item.get("id"), item.get("title")
        if type(card_id) is not int or not isinstance(title, str):
            continue
        if AMENDMENT_TITLE.search(title):
            try:
                amendments[card_id] = (title, amendment_targets(title))
            except ValueError:
                continue
        elif SELECTION_TITLE.search(title):
            try:
                number, _ = order_reference(title)
            except ValueError:
                continue
            selections[card_id] = title
            targets.add(number)
    for card_id, (title, references) in amendments.items():
        if targets.intersection(references):
            yield _read_record(card_id, title, "amendment")
    for card_id, title in selections.items():
        yield _read_record(card_id, title, "selection")
