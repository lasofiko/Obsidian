"""Постоянная очередь worker и ручного запуска."""
import logging

from pydantic import AwareDatetime, JsonValue, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from backend.database.events import save_result
from backend.ml_integration import ModelDeferred, ModelRateLimited, ModelUnavailable, registered_extractor_for_pass
from backend.models.contracts import Candidate, RawDocument
from backend.pipeline import build_event
from backend.repositories.documents import pending_records, save_raw_record
from backend.repositories.registry import engine, get_company_by_inn, registry_ready
from backend.rules import load_rules
from shared.contracts import EventCandidate, RawRecord

logger = logging.getLogger(__name__)


class QueuedDocument(RawDocument):
    metadata: dict[str, JsonValue]
    published_at: AwareDatetime | None = None


class WaitingForRegistry(Exception):
    """The raw records are durable and can be checked after the first import."""


def legacy_document(record):
    fields = dict(document_id=record.source_record_id, text=record.text,
                  source={"name": record.source, "url": record.source_url})
    if record.metadata:
        return QueuedDocument(**fields, metadata=record.metadata, published_at=record.published_at)
    return RawDocument(**fields)


def ingest(value):
    if isinstance(value, RawRecord) or isinstance(value, dict) and "source_record_id" in value:
        return save_raw_record(RawRecord.model_validate(value))
    doc = RawDocument.model_validate(value)
    metadata = value.get("metadata", {}) if isinstance(value, dict) else getattr(value, "metadata", {})
    return save_raw_record(RawRecord(source=doc.source.name, source_url=doc.source.url,
                                     source_record_id=doc.document_id, text=doc.text, metadata=metadata))


def store_candidate(key, record, result, rules):
    detail = None
    if isinstance(result, EventCandidate) or isinstance(result, dict) and "verification" in result:
        result = EventCandidate.model_validate(result)
        if result.raw_record_id != key:
            raise ValueError("Результат относится к другому документу")
        detail = result.model_dump(mode="json")
        status = result.verification
        reason = result.reason
        if status == "conflicting" or status == "verified" and result.identification != "matched":
            status = "unverified"
        quote = next((e.quote for e in result.evidence
                      if e.source_url == record.source_url and e.quote in record.text), None)
        if status != "unverified" and not quote:
            status, reason = "unverified", "Нет цитаты из исходного документа"
        result = dict(status=status, reason=reason, event_key=result.event_key,
                      revision=result.revision, inn=result.inn, event_type=result.event_type,
                      company_name=result.company_name, description=result.description, evidence=quote,
                      event_date=result.event_date)
    candidate = Candidate.model_validate(result)
    if candidate.evidence and candidate.evidence not in record.text:
        candidate = Candidate(status="unverified", reason="Цитата отсутствует в документе")
    if candidate.status == "verified" and get_company_by_inn(candidate.inn) is None:
        candidate = Candidate(status="unverified", reason="ИНН не найден в реестре МСП")
    doc = legacy_document(record)
    return save_result(doc, candidate, build_event(doc, candidate, rules), key, detail)


def _pending():
    after = 0
    while batch := pending_records(after=after):
        if after == 0 and not registry_ready():
            raise WaitingForRegistry
        yield from batch
        after = batch[-1][0]


def process_queue(collect=None, extract=None):
    """extract(id, RawRecord) для нового контракта; текущий ML принимает RawDocument."""
    with engine.begin() as lock:
        if not lock.scalar(text("SELECT pg_try_advisory_xact_lock(6247981)")):
            return {"state": "busy"}
        return _run(collect, extract)


def _run(collect, extract):
    with engine.begin() as conn:
        # Holding the worker lock means an unfinished earlier run lost its process.
        conn.execute(text("UPDATE pipeline_runs SET finished_at=now(),error=:error WHERE finished_at IS NULL"),
                     {"error": "Проход прерван до записи итога. Очередь проверяется повторно."})
        run_id = conn.scalar(text("INSERT INTO pipeline_runs DEFAULT VALUES RETURNING id"))
    processed = published = 0
    waiting = False
    errors = []
    try:
        try:
            if collect is None:
                from collectors.tenders import collect_documents as collect
            for value in collect():
                try:
                    ingest(value)
                except ValidationError as exc:
                    errors.append(f"Некорректный исходный документ: {exc.error_count()} ошибок валидации")
        except (ImportError, OSError) as exc:
            errors.append(str(exc))
        rules = load_rules()
        default_extract = registered_extractor_for_pass() if extract is None else None
        for key, record in _pending():
            try:
                result = default_extract(legacy_document(record)) if default_extract else extract(key, record)
                published += store_candidate(key, record, result, rules)
                processed += 1
            except OperationalError:
                raise
            except ModelRateLimited as exc:
                errors.append(str(exc))
                if default_extract is None:
                    break
            except ModelDeferred:
                continue
            except ModelUnavailable as exc:
                errors.append(f"raw_record {key}: {exc}")
            except ImportError as exc:
                errors.append(str(exc))
                break
            except Exception as exc:
                errors.append(f"raw_record {key}: Временная ошибка ML или сохранения ({type(exc).__name__})")
    except WaitingForRegistry:
        waiting = True
    except OperationalError:
        errors.append("База данных недоступна")
        raise
    except Exception as exc:
        errors.append(f"Ошибка конфигурации или обработки ({type(exc).__name__})")
    finally:
        try:
            with engine.begin() as conn:
                conn.execute(text("UPDATE pipeline_runs SET finished_at=now(),processed=:processed,"
                                  "published=:published,error=:error,waiting_for_registry=:waiting WHERE id=:id"),
                             dict(id=run_id, processed=processed, published=published,
                                  waiting=waiting, error="\n".join(errors) or None))
        except OperationalError:
            logger.exception("Не удалось сохранить итог прохода %s", run_id)
            raise
    state = "error" if errors else "waiting_for_registry" if waiting else "finished"
    return dict(id=run_id, state=state, processed=processed,
                published=published, errors=errors)
