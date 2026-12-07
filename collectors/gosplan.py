"""Поиск свежих протоколов ЕИС 223-ФЗ через публичный API ГосПлан."""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from time import monotonic, sleep
from typing import Literal
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from zipfile import BadZipFile, ZipFile

from pydantic import BaseModel

from backend.models.contracts import RawDocument
from backend.models.event import Source
from collectors.tenders import (
    DEFAULT_DOWNLOAD_CACHE, PDFWithoutText, TenderRateLimited, _write_bytes, download, protocol_pdf_text,
)
from shared.contracts import RawRecord

API = "https://v2test.gosplan.info/fz223/purchases"
PRODUCTION_API = "https://v2.gosplan.info/fz223/purchases"
RAD = "https://tender.lot-online.ru"
EIS_CARD = "https://zakupki.gov.ru/223/purchase/public/purchase/info/common-info.html"
EIS_ATTACHMENT_PATH = "/223/filestore/public/1.0/download/fz223/file.html"
MOSCOW = timezone(timedelta(hours=3))
DEFAULT_CACHE = DEFAULT_DOWNLOAD_CACHE
DEFAULT_MAX_PAGES = 4
PROTOCOL_PREFIXES = ("purchaseProtocol", "purchaseRejection", "epProtocol")
PROTOCOL_CACHE_VERSION = 2
DOCX = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
RAD_DECISION = re.compile(
    r"(?im)^\s*(?:[0-9]+\.\s*)?По результатам ранжировки заявок признать победителем запроса цен:\s*"
    r"(?P<line>[^\n]+(?:\n(?!\s*\d+\.|\s*-)[^\n]+){0,2})"
)
INN_IN_DECISION = re.compile(r"\bИНН(?:\s*/\s*КПП)?\s*:?\s*([0-9]{12}|[0-9]{10})(?![0-9])", re.I)
RAD_COMPANY = re.compile(r'^(ООО|ПАО|АО)\s*[«"]([^»"\n]+)[»"]', re.I)
DECISION_BOUNDARY = re.compile(r"юридический адрес|\bадрес\b|на право заключения|стоимость выполнения", re.I)
API_REQUEST_INTERVAL_SECONDS = 1.0
logger = logging.getLogger(__name__)


class Participant(BaseModel):
    role: Literal["customer", "participant", "winner"]
    inn: str | None = None
    name: str | None = None
    lot_number: str | None = None
    application_number: str | None = None
    rank: str | None = None


class ProtocolRecord(BaseModel):
    raw_document: RawDocument
    source_id: str
    purchase_number: str
    protocol_number: str | None
    revision: str | None
    source_status: str | None = None
    kind: Literal["final", "cancellation", "protocol"]
    published_at: datetime
    received_at: datetime
    event_date: date | None
    participants: list[Participant]
    attachment_urls: list[str]
    representation: Literal["pdf", "docx", "structured"]

    def as_queue_record(self) -> RawRecord:
        document = self.raw_document
        metadata = self.model_dump(mode="json", exclude={"raw_document", "received_at"})
        winners = {p.inn for p in self.participants if p.role == "winner" and p.inn}
        return RawRecord(
            source=document.source.name, source_url=document.source.url, source_record_id=document.document_id,
            text=document.text, published_at=self.published_at, collected_at=self.received_at,
            inn=next(iter(winners)) if len(winners) == 1 else None, metadata={"protocol": metadata},
        )


class _AttachmentLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: dict[str, str] = {}

    def handle_starttag(self, tag, attrs):
        info = dict(attrs)
        name, href = info.get("value"), info.get("href")
        if tag == "a" and name and href and href.startswith("/etp/downloadppf?"):
            self.links[name.strip()] = urljoin(RAD, href)


def _source_datetime(value: str) -> datetime:
    observed = datetime.fromisoformat(value)
    return observed if observed.tzinfo else observed.replace(tzinfo=MOSCOW)


def _api_key() -> str:
    key = os.environ.get("GOSPLAN_API_KEY", "").strip()
    if not re.fullmatch(r"[!-~]+", key):
        raise ValueError("Для продуктового ГосПлана нужен корректный GOSPLAN_API_KEY")
    return key


def _api_endpoint() -> str:
    environment = os.environ.get("GOSPLAN_ENVIRONMENT", "test")
    if environment == "test":
        return API
    if environment == "production":
        _api_key()
        return PRODUCTION_API
    raise ValueError("GOSPLAN_ENVIRONMENT должен быть test или production")


def _get_json(url: str, *, cache_dir: Path | None = None):
    headers = {"apikey": _api_key()} if url.startswith((f"{PRODUCTION_API}?", f"{PRODUCTION_API}/")) else None
    try:
        options = {"cache_dir": cache_dir}
        if headers:
            options["headers"] = headers
        return json.loads(download(url, **options))
    except (ValueError, UnicodeError) as exc:
        raise OSError(f"Некорректный JSON от {url}") from exc


def _purchase_details(number: str, *, api: str, cache_dir: Path | None = None) -> dict:
    if not re.fullmatch(r"[0-9]{11}", number):
        raise ValueError("Номер закупки 223-ФЗ должен содержать 11 цифр")
    purchase = _get_json(f"{api}/{number}", cache_dir=cache_dir)
    if not isinstance(purchase, dict) or purchase.get("purchase_number") != number:
        raise OSError("Неверная карточка закупки")
    return purchase


def _objects(value) -> list[dict]:
    if isinstance(value, dict):
        return [value]
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _is_protocol(document: dict) -> bool:
    doc_type = document.get("doc_type")
    return isinstance(doc_type, str) and doc_type.startswith(PROTOCOL_PREFIXES)


def _eis_attachment(value) -> str | None:
    if not isinstance(value, str):
        return None
    address = urlsplit(value)
    if address.scheme != "https" or address.netloc != "zakupki.gov.ru" or address.path != EIS_ATTACHMENT_PATH:
        return None
    query = re.fullmatch(r"uid=[a-fA-F0-9]{32}", address.query)
    if query and not address.fragment:
        return f"https://zakupki.gov.ru{EIS_ATTACHMENT_PATH}?{query[0]}"
    return None


def _rad_card(docs: list[dict]) -> str | None:
    for doc in reversed(sorted(docs, key=lambda item: item.get("published_at", ""))):
        original = urlsplit(doc.get("source", {}).get("urlVSRZ") or "")
        token = parse_qs(original.query).get("OfferCard.offerUUID", [])
        if original.hostname == "tender.lot-online.ru" and token:
            return f"{RAD}/etp/app/OfferCard/page?{urlencode({'OfferCard.offerUUID': token[0]})}"
    return None


def _docx_text(payload: bytes, url: str) -> str:
    try:
        with ZipFile(BytesIO(payload)) as archive:
            item = archive.getinfo("word/document.xml")
            if item.file_size > 16 * 1024 * 1024:
                raise OSError("XML протокола DOCX превышает 16 МиБ")
            root = ET.fromstring(archive.read(item))
    except (BadZipFile, ET.ParseError, KeyError) as exc:
        raise OSError(f"Не удалось прочитать DOCX-протокол {url}") from exc
    lines = ("".join(node.text or "" for node in p.iter(DOCX + "t")).strip() for p in root.iter(DOCX + "p"))
    text = "\n".join(line for line in lines if line)
    if not text:
        raise OSError(f"В DOCX-протоколе нет извлекаемого текста {url}")
    return text


def _inn(value) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"(?:[0-9]{10}|[0-9]{12})", value) else None


def _optional_text(value) -> str | None:
    return str(value) if isinstance(value, (str, int)) else None


def _participants(source: dict, purchase: dict, kind: str, original_text: str | None) -> list[Participant]:
    org = source.get("customer", {}).get("mainInfo", {})
    result = []
    customer_inn = _inn(org.get("inn")) or _inn(purchase.get("customer"))
    if customer_inn:
        result.append(Participant(role="customer", inn=customer_inn, name=org.get("fullName")))
    lots = _objects(source.get("lotApplicationsList", {}).get("protocolLotApplications"))
    for lot in lots:
        number = lot.get("lot", {}).get("ordinalNumber")
        for app in _objects(lot.get("application")):
            supplier = app.get("supplier", {})
            if not isinstance(supplier, dict):
                supplier = {}
            result.append(Participant(
                role="winner" if kind == "final" and str(app.get("winnerIndication")).lower() in ("t", "true", "1") else "participant",
                inn=_inn(supplier.get("inn") or app.get("inn")), name=supplier.get("name") or supplier.get("fullName"),
                lot_number=_optional_text(number), application_number=_optional_text(app.get("applicationNumber")),
                rank=_optional_text(app.get("commissionDecisionPlace")),
            ))
    if original_text and kind == "final" and len(lots) == 1:
        decisions = list(RAD_DECISION.finditer(original_text))
        if len(decisions) == 1:
            winner_line = DECISION_BOUNDARY.split(decisions[0]["line"], maxsplit=1)[0].strip()
            company = RAD_COMPANY.match(winner_line)
            identifiers = set(INN_IN_DECISION.findall(winner_line))
            if company and len(identifiers) == 1 and customer_inn not in identifiers:
                (winner_inn,) = identifiers
                if not any(p.inn for p in result if p.role == "winner"):
                    result.append(Participant(
                        role="winner", inn=winner_inn, name=f"{company[1]} «{company[2]}»",
                        lot_number=_optional_text(lots[0].get("lot", {}).get("ordinalNumber")),
                    ))
    return result


def _record(purchase: dict, doc: dict, received_at: datetime, card: str | None,
            links: dict[str, str], cache_dir: Path | None) -> ProtocolRecord:
    number, source = purchase["purchase_number"], doc["source"]
    source_id = source["guid"]
    revision = str(source["version"]) if source.get("version") is not None else None
    document_id = f"eis223:{source_id}:{revision or '0'}"
    protocol_number = source.get("registrationNumber") or source.get("cancelNoticeRegistrationNumber")
    rejection = doc["doc_type"].startswith("purchaseRejection")
    title = source.get("typeName") or ("Извещение об отказе от проведения закупки" if rejection else "Протокол")
    normalized = title.casefold()
    if rejection or "протокол отмен" in normalized:
        kind = "cancellation"
        event_value = source.get("rejectionDate") or source.get("cancellationDate")
    elif re.search(r"подведени\w* итогов|итоговый протокол", normalized):
        kind = "final"
        event_value = source.get("procedureDate") or source.get("protocolSignDate")
    else:
        kind = "protocol"
        event_value = source.get("procedureDate")

    attachments = _objects(source.get("attachments", {}).get("document"))
    attachment_urls = list(dict.fromkeys(item["url"] for item in attachments if item.get("url")))
    url = card or f"{EIS_CARD}?{urlencode({'regNumber': number})}"
    representation = "structured"
    original_text = None
    for item in attachments:
        filename = item.get("fileName", "").strip()
        extension = Path(filename).suffix.lower()
        attachment_url = links.get(filename) or _eis_attachment(item.get("url"))
        if attachment_url and extension in (".pdf", ".docx"):
            payload = download(attachment_url, cache_dir=cache_dir)
            url = attachment_url
            representation = extension[1:]
            original_text = (
                protocol_pdf_text(payload, url, document_id, cache_dir=cache_dir)
                if extension == ".pdf" else _docx_text(payload, url)
            )
            attachment_urls = list(dict.fromkeys([url, *attachment_urls]))
            break

    participants = _participants(source, purchase, kind, original_text)
    text = original_text or "\n".join([
        title, f"Закупка ЕИС {number}", f"Документ {protocol_number or source_id}",
        purchase.get("object_info") or source.get("name") or "",
        source.get("causeForRejection") or "",
        *[" ".join(filter(None, (p.role, p.lot_number, p.application_number, p.rank, p.name, p.inn))) for p in participants],
    ])
    return ProtocolRecord(
        raw_document=RawDocument(document_id=document_id, source=Source(name="ЕИС 223-ФЗ", url=url), text=text),
        source_id=source_id, purchase_number=number, protocol_number=protocol_number, revision=revision,
        source_status=_optional_text(source.get("status")), kind=kind,
        published_at=_source_datetime(doc["published_at"]), received_at=received_at,
        event_date=date.fromisoformat(event_value[:10]) if event_value else None,
        participants=participants, attachment_urls=attachment_urls, representation=representation,
    )


def _protocols(purchase: dict, received_at: datetime, *, cache_dir: Path | None = None) -> list[ProtocolRecord]:
    docs = _objects(purchase.get("docs"))
    candidates = [doc for doc in docs if _is_protocol(doc)]
    if any(not doc.get("source", {}).get("guid") or not doc.get("published_at") for doc in candidates):
        raise OSError(f"Неполные документы закупки {purchase.get('purchase_number')}")
    card = _rad_card(docs)
    parser = _AttachmentLinks()
    if card and candidates:
        parser.feed(download(card, cache_dir=cache_dir).decode("utf-8", errors="replace"))
    try:
        records = [_record(purchase, doc, received_at, card, parser.links, cache_dir) for doc in candidates]
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise OSError(f"Некорректные поля протокола закупки {purchase.get('purchase_number')}") from exc
    unique = {record.raw_document.document_id: record for record in records}
    return sorted(unique.values(), key=lambda record: (record.published_at, record.raw_document.document_id))


def protocol_records_for_purchase(number: str) -> list[ProtocolRecord]:
    """Получить протоколы по номеру закупки, включая опубликованные отмены."""
    purchase = _purchase_details(number, api=_api_endpoint())
    if not isinstance(purchase.get("docs"), (list, dict)):
        raise OSError(f"ГосПлан не вернул документы закупки {number}")
    return _protocols(purchase, datetime.now(timezone.utc))


def _cache_write(path: Path, payload: dict) -> None:
    _write_bytes(path, json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _cache_read(path: Path) -> dict:
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise OSError(f"Некорректный кэш ГосПлана: {path.name}") from exc


def _catalogue_filters() -> dict[str, str]:
    customer = os.environ.get("GOSPLAN_CUSTOMER", "").strip()
    classifier = os.environ.get("GOSPLAN_CLASSIFIER", "").strip()
    if customer and not re.fullmatch(r"[0-9]{10}", customer):
        raise ValueError("GOSPLAN_CUSTOMER должен содержать 10 цифр ИНН заказчика")
    if classifier and not re.fullmatch(r"[0-9]{2}(?:\.[0-9]{1,3}){0,3}", classifier):
        raise ValueError("GOSPLAN_CLASSIFIER должен содержать код или префикс ОКПД2")
    return {key: value for key, value in (("customer", customer), ("classifier", classifier)) if value}


def _catalogue(state, state_path, filters, since, until, limit, max_pages, fetch, failures):
    pending = state["pending"]
    cursor = state.get("cursor") or {}
    update_start = (_source_datetime(state["covered_until"]) - timedelta(seconds=1)
                    if state.get("covered_until") else since)
    window = cursor.get("since", update_start.isoformat())
    window_end = cursor.get("until", until.isoformat())
    published_since = cursor.get("published_since", since.isoformat())
    start = _source_datetime(published_since)
    skip = cursor.get("skip", 0)
    previous_page = cursor.get("previous_page")
    for _ in range(max_pages):
        params = urlencode({
                **filters, "updated_after": window, "updated_before": window_end,
                "sort": "updated_at_asc", "limit": limit, "skip": skip,
        })
        items = fetch(f"?{params}")
        if not isinstance(items, list):
            raise OSError("ГосПлан вернул неожиданный формат списка закупок")
        page = hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()
        if page == previous_page:
            state["cursor"] = None
            _cache_write(state_path, state)
            raise OSError(f"ГосПлан повторил страницу списка закупок при skip={skip}")
        for item in items:
            try:
                number = item["purchase_number"]
                if not re.fullmatch(r"[0-9]{11}", number):
                    raise ValueError
                stamp = [item["updated_at"], item["docs"]]
                _source_datetime(stamp[0])
                if stamp[1] is not None and not isinstance(stamp[1], (list, dict)):
                    raise ValueError
                relevant = any(
                    _is_protocol(doc) and _source_datetime(doc["published_at"]) >= start
                    for doc in _objects(stamp[1])
                )
            except (TypeError, KeyError, ValueError):
                failures.append(f"некорректная запись списка закупок при skip={skip}")
                continue
            if relevant:
                first_seen_window = pending.get(number, {}).get("since", published_since)
                customer = _inn(item.get("customer"))
                pending[number] = {"stamp": stamp, "since": first_seen_window, "customer": customer}
        if len(items) < limit:
            state["cursor"] = None
            state["covered_until"] = window_end
            _cache_write(state_path, state)
            return
        skip += len(items)
        previous_page = page
        state["cursor"] = {"since": window, "until": window_end, "published_since": published_since,
                           "skip": skip, "previous_page": previous_page}
        _cache_write(state_path, state)
    logger.warning("ГосПлан: обход каталога продолжится со смещения %s", skip)


def collect_protocol_records(
    *, since: datetime | None = None, limit: int = 50, detail_budget: int = 5,
    max_pages: int = DEFAULT_MAX_PAGES, cache_dir: Path | None = None,
) -> Iterator[ProtocolRecord]:
    """Обойти каталог закупок по 223-ФЗ и обработать сохранённую очередь карточек."""
    if not 1 <= limit <= 100 or detail_budget < 1 or max_pages < 1:
        raise ValueError("GOSPLAN_LIMIT: 1–100. GOSPLAN_DETAIL_BUDGET и GOSPLAN_MAX_PAGES: от 1")
    api = _api_endpoint()
    filters = _catalogue_filters()
    received_at = datetime.now(timezone.utc)
    since = since or received_at - timedelta(days=7)
    if since.tzinfo is None:
        since = since.replace(tzinfo=MOSCOW)
    cache_dir = cache_dir or Path(os.environ.get("GOSPLAN_CACHE_DIR") or DEFAULT_CACHE)
    scope = hashlib.sha256(urlencode({**filters, "api": api}).encode()).hexdigest()
    state_path = cache_dir / ".catalogue" / f"{scope}.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with state_path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = _cache_read(state_path) or {"pending": {}}
        yield from _collect_queued(
            state, state_path, api, filters, since, received_at, limit, detail_budget, max_pages, cache_dir,
        )


def _collect_queued(state, state_path, api, filters, since, received_at, limit, detail_budget, max_pages, cache_dir):
    last_request = None

    def pace():
        nonlocal last_request
        if last_request is not None:
            delay = API_REQUEST_INTERVAL_SECONDS - (monotonic() - last_request)
            if delay > 0:
                sleep(delay)
        last_request = monotonic()

    def fetch(query):
        pace()
        return _get_json(f"{api}{query}", cache_dir=cache_dir)

    failures = []
    catalogue_error = None
    used = 0
    try:
        _catalogue(state, state_path, filters, since, received_at, limit, max_pages, fetch, failures)
    except OSError as exc:
        catalogue_error = exc
        if isinstance(exc, TenderRateLimited):
            used = detail_budget

    pending = state["pending"]
    attempted = {}
    records_dir = cache_dir if api == API else cache_dir / "production"
    for number, item in pending.items():
        stamp = item["stamp"]
        path = records_dir / (item.get("customer") or filters.get("customer", "all")) / f"{number}.json"
        cached = _cache_read(path)
        deferred = cached.get("deferred")
        if cached.get("stamp") == stamp and cached.get("parser_version") == PROTOCOL_CACHE_VERSION:
            records = [ProtocolRecord.model_validate(record) for record in cached["records"]]
        elif cached.get("ocr_required") == stamp:
            failures.append(f"{number}: исходный PDF ожидает OCR")
            continue
        elif deferred and deferred["stamp"] == stamp and _source_datetime(deferred["retry_at"]) > received_at:
            failures.append(f"{number}: HTTP 429 от {deferred['url']}. Повтор после {deferred['retry_at']}")
            continue
        elif used < detail_budget:
            used += 1
            attempted[number] = item
            pace()
            try:
                purchase = _purchase_details(number, api=api, cache_dir=cache_dir)
            except OSError as exc:
                failures.append(f"{number}: {exc}")
                if isinstance(exc, TenderRateLimited):
                    # The remaining cached purchases can still be emitted without API requests.
                    used = detail_budget
                continue
            if purchase.get("updated_at") != stamp[0]:
                failures.append(f"{number}: список и карточка ГосПлана имеют разные версии")
                continue
            if not isinstance(purchase.get("docs"), (list, dict)):
                failures.append(f"{number}: ГосПлан не вернул документы закупки")
                continue
            try:
                fresh = _protocols(purchase, received_at, cache_dir=cache_dir)
            except TenderRateLimited as exc:
                # Do not publish a partial set of decisions for a purchase.
                _cache_write(path, {**cached, "deferred": {
                    "stamp": stamp, "url": exc.url, "retry_at": exc.retry_at.isoformat(),
                }})
                failures.append(f"{number}: {exc}")
                continue
            except PDFWithoutText:
                _cache_write(path, {**cached, "ocr_required": stamp})
                failures.append(f"{number}: исходный PDF ожидает OCR")
                continue
            except OSError as exc:
                failures.append(f"{number}: {exc}")
                continue
            old = {r["raw_document"]["document_id"]: ProtocolRecord.model_validate(r) for r in cached.get("records", [])}
            records = []
            for record in fresh:
                previous = old.get(record.raw_document.document_id)
                if previous and record.model_copy(update={"received_at": previous.received_at}) == previous:
                    record = previous
                records.append(record)
            _cache_write(path, {
                "stamp": stamp, "parser_version": PROTOCOL_CACHE_VERSION,
                "records": [record.model_dump(mode="json") for record in records],
            })
        else:
            continue
        recorded_since = _source_datetime(item["since"])
        yield from (record for record in records if record.published_at >= recorded_since)
        attempted[number] = None
    # Keep untouched items ahead of failures. A failing attachment cannot consume every pass.
    for number, item in attempted.items():
        pending.pop(number)
        if item is not None:
            pending[number] = item
    if attempted:
        _cache_write(state_path, state)
    if pending:
        logger.warning("ГосПлан: карточек в сохранённой очереди: %s", len(pending))
    if catalogue_error:
        raise catalogue_error
    if failures:
        raise OSError("Не получены протоколы ГосПлана: " + "; ".join(failures[:5]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", type=_source_datetime, help="Начало периода в ISO 8601")
    parser.add_argument("--limit", type=int, default=50, help="Размер страницы поиска")
    parser.add_argument("--details", type=int, default=5, help="Максимум запросов карточек за проход")
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES, help="Максимум страниц списка за проход")
    args = parser.parse_args()
    for record in collect_protocol_records(
        since=args.since, limit=args.limit, detail_budget=args.details, max_pages=args.max_pages,
    ):
        print(record.model_dump_json())


if __name__ == "__main__":
    main()
