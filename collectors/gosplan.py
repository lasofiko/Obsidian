"""Поиск свежих протоколов ЕИС 223-ФЗ через публичный API ГосПлан."""

import argparse
import json
import os
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from typing import Literal
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from zipfile import BadZipFile, ZipFile

from pydantic import BaseModel

from backend.models.contracts import RawDocument
from backend.models.event import Source
from collectors.tenders import DEFAULT_DOWNLOAD_CACHE, TenderRateLimited, _pdf_text, download
from shared.contracts import RawRecord

API = "https://v2test.gosplan.info/fz223/purchases"
RAD = "https://tender.lot-online.ru"
EIS_CARD = "https://zakupki.gov.ru/223/purchase/public/purchase/info/common-info.html"
MOSCOW = timezone(timedelta(hours=3))
CUSTOMER = "5260200603"
DEFAULT_CACHE = DEFAULT_DOWNLOAD_CACHE
PROTOCOL_TYPES = {"purchaseProtocol", "purchaseRejection"}
DOCX = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
RAD_DECISION = re.compile(
    r"(?im)^\s*(?:[0-9]+\.\s*)?По результатам ранжировки заявок признать победителем запроса цен:\s*"
    r"(?P<line>[^\n]+(?:\n(?!\s*\d+\.|\s*-)[^\n]+){0,2})"
)
INN_IN_DECISION = re.compile(r"\bИНН(?:\s*/\s*КПП)?\s*:?\s*([0-9]{12}|[0-9]{10})(?![0-9])", re.I)
RAD_COMPANY = re.compile(r'^(ООО|ПАО|АО)\s*[«"]([^»"\n]+)[»"]', re.I)
DECISION_BOUNDARY = re.compile(r"юридический адрес|\bадрес\b|на право заключения|стоимость выполнения", re.I)
API_REQUEST_INTERVAL_SECONDS = 1.0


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


def _get_json(url: str, *, cache_dir: Path | None = None):
    try:
        return json.loads(download(url, cache_dir=cache_dir))
    except (ValueError, UnicodeError) as exc:
        raise OSError(f"Некорректный JSON от {url}") from exc


def _purchase_details(number: str, *, cache_dir: Path | None = None) -> dict:
    if not re.fullmatch(r"[0-9]{11}", number):
        raise ValueError("Номер закупки 223-ФЗ должен содержать 11 цифр")
    purchase = _get_json(f"{API}/{number}", cache_dir=cache_dir)
    if not isinstance(purchase, dict) or purchase.get("purchase_number") != number:
        raise OSError("Неверная карточка закупки")
    return purchase


def _objects(value) -> list[dict]:
    if isinstance(value, dict):
        return [value]
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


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
    protocol_number = source.get("registrationNumber") or source.get("cancelNoticeRegistrationNumber")
    title = source.get("typeName") or ("Извещение об отказе от проведения закупки" if doc["doc_type"] == "purchaseRejection" else "Протокол")
    normalized = title.casefold()
    if doc["doc_type"] == "purchaseRejection" or "протокол отмен" in normalized:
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
        attachment_url = links.get(filename)
        if attachment_url and extension in (".pdf", ".docx"):
            payload = download(attachment_url, cache_dir=cache_dir)
            url = attachment_url
            representation = extension[1:]
            original_text = _pdf_text(payload, url) if extension == ".pdf" else _docx_text(payload, url)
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
        raw_document=RawDocument(document_id=f"eis223:{source_id}:{revision or '0'}", source=Source(name="ЕИС 223-ФЗ", url=url), text=text),
        source_id=source_id, purchase_number=number, protocol_number=protocol_number, revision=revision,
        source_status=_optional_text(source.get("status")), kind=kind,
        published_at=_source_datetime(doc["published_at"]), received_at=received_at,
        event_date=date.fromisoformat(event_value[:10]) if event_value else None,
        participants=participants, attachment_urls=attachment_urls, representation=representation,
    )


def _protocols(purchase: dict, received_at: datetime, *, cache_dir: Path | None = None) -> list[ProtocolRecord]:
    docs = _objects(purchase.get("docs"))
    candidates = [doc for doc in docs if doc.get("doc_type") in PROTOCOL_TYPES]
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
    purchase = _purchase_details(number)
    if not isinstance(purchase.get("docs"), (list, dict)):
        raise OSError(f"ГосПлан не вернул документы закупки {number}")
    return _protocols(purchase, datetime.now(timezone.utc))


def _cache_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(payload, handle, ensure_ascii=False)
            handle.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def collect_protocol_records(
    *, since: datetime | None = None, limit: int = 50, detail_budget: int = 5, cache_dir: Path | None = None,
) -> Iterator[ProtocolRecord]:
    """Обновить недавние закупки заказчика и выдать протоколы с метаданными, включая отмены."""
    if not 1 <= limit <= 100 or not 1 <= detail_budget <= 8:
        raise ValueError("Лимит списка — 1–100, деталей за проход — 1–8")
    customer = os.environ.get("GOSPLAN_CUSTOMER", CUSTOMER)
    if not re.fullmatch(r"[0-9]{10}", customer):
        raise ValueError("GOSPLAN_CUSTOMER должен содержать 10 цифр ИНН заказчика")
    received_at = datetime.now(timezone.utc)
    since = since or received_at - timedelta(days=7)
    if since.tzinfo is None:
        since = since.replace(tzinfo=MOSCOW)
    cache_dir = cache_dir or Path(os.environ.get("GOSPLAN_CACHE_DIR") or DEFAULT_CACHE)
    params = urlencode({"customer": customer, "classifier": "42", "updated_after": since.isoformat(),
                        "sort": "updated_at_desc", "limit": limit})
    last_request = monotonic()
    items = _get_json(f"{API}?{params}", cache_dir=cache_dir)
    if not isinstance(items, list):
        raise OSError("ГосПлан вернул неожиданный формат списка закупок")
    used = 0
    failures = []
    for item in items:
        if not isinstance(item, dict):
            failures.append("некорректная запись закупки")
            continue
        number = item.get("purchase_number", "")
        if not isinstance(number, str) or not re.fullmatch(r"[0-9]{11}", number):
            failures.append("некорректный номер закупки")
            continue
        stamp = [item.get("updated_at"), item.get("docs")]
        if not any(d.get("doc_type") in PROTOCOL_TYPES and d.get("published_at")
                   and _source_datetime(d["published_at"]) >= since for d in _objects(stamp[1])):
            continue
        path = cache_dir / customer / f"{number}.json"
        cached = json.loads(path.read_bytes()) if path.exists() else {}
        deferred = cached.get("deferred")
        if cached.get("stamp") == stamp:
            records = [ProtocolRecord.model_validate(record) for record in cached["records"]]
        elif deferred and deferred["stamp"] == stamp and _source_datetime(deferred["retry_at"]) > received_at:
            failures.append(f"{number}: HTTP 429 от {deferred['url']}. Повтор после {deferred['retry_at']}")
            continue
        elif used < detail_budget:
            used += 1
            delay = API_REQUEST_INTERVAL_SECONDS - (monotonic() - last_request)
            if delay > 0:
                sleep(delay)
            last_request = monotonic()
            try:
                purchase = _purchase_details(number, cache_dir=cache_dir)
            except OSError as exc:
                failures.append(f"{number}: {exc}")
                if isinstance(exc, TenderRateLimited):
                    # The remaining cached purchases can still be emitted without API requests.
                    used = detail_budget
                continue
            if purchase.get("updated_at") != item.get("updated_at"):
                continue  # Список и карточка обновились в разные моменты. Повторить на следующем проходе.
            try:
                fresh = _protocols(purchase, received_at, cache_dir=cache_dir)
            except TenderRateLimited as exc:
                # Do not publish a partial set of decisions for a purchase.
                _cache_write(path, {**cached, "deferred": {
                    "stamp": stamp, "url": exc.url, "retry_at": exc.retry_at.isoformat(),
                }})
                failures.append(f"{number}: {exc}")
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
            _cache_write(path, {"stamp": stamp, "records": [record.model_dump(mode="json") for record in records]})
        else:
            continue
        yield from (record for record in records if record.published_at >= since)
    if failures:
        raise OSError("Не получены протоколы ГосПлана: " + "; ".join(failures[:5]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", type=_source_datetime, help="Начало периода в ISO 8601")
    parser.add_argument("--limit", type=int, default=50, help="Размер страницы поиска")
    parser.add_argument("--details", type=int, default=5, help="Максимум запросов карточек за проход")
    args = parser.parse_args()
    for record in collect_protocol_records(since=args.since, limit=args.limit, detail_budget=args.details):
        print(record.model_dump_json())


if __name__ == "__main__":
    main()
