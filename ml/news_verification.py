"""Verify news about tender wins against original 223-FZ protocols."""

import logging
import re
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel

from backend.models.event import Source
from collectors.gosplan import protocol_records_for_purchase
from collectors.news_storage import RawNews, archive_rows, news_lock
from ml.deduplicator import normalize_lot
from ml.entity_resolver import company_name_key
from ml.news_parser import NewsResult, _validate_evidence
from ml.rad_protocol import ProtocolMetadataError, check_protocol_metadata, extract_rad_protocol, rad_source_lot
from ml.validator import _lot_references, validate_protocol, winner_registry_name

logger = logging.getLogger(__name__)
PURCHASE_NUMBER = re.compile(r"\b(?:закупк[аеиу]|закупкой|извещени[еяию])\s*(?:№\s*)?([0-9]{11})(?![0-9])", re.I)
RECHECK_SECONDS = 24 * 60 * 60
RETRY_SECONDS = 15 * 60


class ProtocolProof(BaseModel):
    source: Source
    quote: str
    inn: str
    lot: str


class Verification(BaseModel):
    document_id: str
    event_index: int
    checked_at: float
    retry_at: float
    news_source: Source
    status: Literal["confirmed", "unconfirmed", "source_unavailable"]
    reason: str
    purchase_number: str | None = None
    proof: ProtocolProof | None = None


def _article_purchase(article, result, event):
    if article is None or article.source != result.source:
        raise ValueError("Исходная статья или её URL не совпадают с результатом извлечения")
    _validate_evidence(article, event)
    if event.stage != "completed":
        raise ValueError("Новость не утверждает, что победитель уже определён")
    _, separator, body = article.text.partition("\n\n")
    numbers = set(PURCHASE_NUMBER.findall(body if separator else article.text))
    if len(numbers) != 1:
        raise ValueError("В исходной статье нет однозначного номера закупки 223-ФЗ")
    return numbers.pop()


def verify_protocol(number, article_source, event, records):
    finals = [record for record in records if record.kind == "final"]
    if not finals or len({record.protocol_number for record in finals}) != 1:
        raise ValueError("В ЕИС нет однозначного итогового протокола")
    final = max(finals, key=lambda record: record.published_at)
    if sum(record.published_at == final.published_at for record in finals) > 1:
        raise ValueError("ЕИС вернула несколько итогов с одинаковым временем публикации")
    if any(record.kind == "cancellation" and record.published_at >= final.published_at for record in records):
        raise ValueError("После итогов опубликована отмена или отказ от закупки")
    document = final.raw_document
    if (final.representation not in ("pdf", "docx") or document.source.url.host != "tender.lot-online.ru"
            or document.source.url.host == article_source.url.host):
        raise ValueError("Доступный оригинал протокола независимой ЭТП не найден")
    protocol = final.as_queue_record().metadata["protocol"]
    try:
        facts = extract_rad_protocol(document.text, protocol=protocol)
        if not facts or facts.outcome != "won" or facts.purchase_number != number or not facts.inn:
            raise ValueError("Оригинал не подтверждает победу в строительной закупке")
        check_protocol_metadata(protocol, facts)
        source_lot = rad_source_lot(protocol, number, facts.inn)
        validation = validate_protocol(document.text, facts, source_lot=source_lot)
    except ProtocolMetadataError as exc:
        raise ValueError(str(exc)) from exc
    if validation.error or validation.cancellation:
        raise ValueError(validation.error or "В итоговом протоколе зафиксирована отмена")
    names = {company_name_key(facts.company_name), company_name_key(winner_registry_name(facts))}
    if company_name_key(event.company_name or "") not in names or event.inn and event.inn != facts.inn:
        raise ValueError("Компания в статье и победитель в протоколе различаются")
    lots = _lot_references(normalize_lot(event.evidence))
    if lots and lots != {normalize_lot(facts.lot)}:
        raise ValueError("Статья и протокол указывают на разные лоты")
    if event.event_date and event.event_date != facts.event_date:
        raise ValueError("Дата итога в статье не подтверждается протоколом")
    return ProtocolProof(source=document.source, quote=facts.evidence, inn=facts.inn, lot=facts.lot)


def _rows(path, model):
    with path.open("rb") as stream:
        yield from archive_rows(stream, model)


def _save_verifications(output, rows):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            for row in rows:
                stream.write(row.model_dump_json() + "\n")
            stream.close()
            temporary.replace(output)
        finally:
            temporary.unlink(missing_ok=True)


def verify_pending_tenders(data_dir: Path, *, lookup=protocol_records_for_purchase):
    """Check one previously unreviewed or due claim on each source poll."""
    extracted = data_dir / "news-events.jsonl"
    articles = data_dir / "news.jsonl"
    if not extracted.exists() or not articles.exists():
        return False
    output = data_dir / "news-verification.jsonl"
    with news_lock(output.with_suffix(".lock")):
        previous = {}
        if output.exists():
            previous = {(row.document_id, row.event_index): row for row in _rows(output, Verification)}
        now = time.time()
        due = []
        for result in _rows(extracted, NewsResult):
            for index, event in enumerate(result.events):
                if event.event_type == "tender_won" and event.scope == "company":
                    checked = previous.get((result.document_id, index))
                    if checked is None or checked.retry_at <= now:
                        due.append((checked.checked_at if checked else 0, index, result, event))
        if not due:
            return not any(row.status == "source_unavailable" for row in previous.values())
        _, index, result, event = min(due, key=lambda item: item[0])
        article = next((row for row in _rows(articles, RawNews) if row.document_id == result.document_id), None)
        number, proof = None, None
        retry_at = now + RECHECK_SECONDS
        status = "unconfirmed"
        try:
            number = _article_purchase(article, result, event)
            proof = verify_protocol(number, result.source, event, lookup(number))
            reason = "Победитель и лот подтверждены исходным протоколом ЭТП"
            status = "confirmed"
        except ValueError as exc:
            reason = str(exc)
        except OSError as exc:
            reason = f"Первоисточник временно недоступен ({type(exc).__name__})"
            retry_at = max(now + RETRY_SECONDS, getattr(exc, "retry_at", None).timestamp()
                           if getattr(exc, "retry_at", None) else 0)
            status = "source_unavailable"
        assessment = Verification(document_id=result.document_id, event_index=index, checked_at=now,
                                  retry_at=retry_at, news_source=result.source, status=status, purchase_number=number,
                                  proof=proof, reason=reason)
        previous[(result.document_id, index)] = assessment
        _save_verifications(output, previous.values())
        logger.info("Перепроверка новости %s: %s", result.document_id, reason)
        return status != "source_unavailable"
