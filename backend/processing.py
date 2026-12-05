"""Постоянная очередь worker и ручного запуска."""
import logging
import os

from pydantic import AwareDatetime, JsonValue, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from backend.database.events import save_queue_result
from backend.ml_integration import (
    ModelDeferred, ModelRateLimited, ModelUnavailable, cancellation_target_for_final,
    extract_cancellation_for_final, registered_extractor_for_pass,
)
from backend.models.contracts import PRIMARY_EVIDENCE_KINDS, Candidate, RawDocument
from backend.pipeline import build_event
from backend.repositories.documents import later_cancellations, pending_records, save_raw_record
from backend.repositories import sector
from backend.repositories.registry import engine, get_company_by_inn, registry_ready
from backend.rules import load_rules
from ml.support_program import UnsupportedSupportProgram
from shared.contracts import EventCandidate, LocatedEvidence, RawRecord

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
        items = [item for item in result.evidence if item.matches(record.source_url, record.text)]
        kind = PRIMARY_EVIDENCE_KINDS.get(status)
        if kind and any(isinstance(item, LocatedEvidence) for item in result.evidence):
            primary = next((item for item in items if isinstance(item, LocatedEvidence) and item.kind == kind), None)
            if primary:
                items = [primary, *(item for item in items if item != primary)]
            quote = primary.quote if primary else None
        else:
            quote = items[0].quote if items else None
        if status != "unverified" and not quote:
            status, reason = "unverified", "Нет цитаты из исходного документа"
        result = dict(status=status, reason=reason, event_key=result.event_key,
                      revision=result.revision, inn=result.inn, event_type=result.event_type,
                      company_name=result.company_name, description=result.description, evidence=quote,
                      event_date=result.event_date, evidence_items=items, attributes=result.attributes)
    candidate = Candidate.model_validate(result)
    doc = legacy_document(record)
    if not candidate.evidence_matches(doc):
        candidate = Candidate(status="unverified", reason="Цитата отсутствует в документе")
    if candidate.status == "verified" and get_company_by_inn(candidate.inn) is None:
        candidate = Candidate(status="unverified", reason="ИНН не найден в реестре МСП")
    if detail is not None and candidate.evidence_items:
        detail["evidence_items"] = candidate.publication_evidence(doc.source.url)
    cancellations = []
    target = cancellation_target_for_final(doc, candidate)
    if target is not None:
        for raw_id, cancellation in later_cancellations(target.purchase_number, record.published_at):
            cancellation_doc = legacy_document(cancellation)
            cancellation_candidate = extract_cancellation_for_final(cancellation_doc, target)
            if cancellation_candidate is not None:
                cancellations.append((raw_id, cancellation_doc, cancellation_candidate))
    return save_queue_result(doc, candidate, build_event(doc, candidate, rules), key, detail, cancellations)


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


def _sources(override):
    if override is not None:
        yield override
        return
    from collectors.tenders import collect_documents

    yield collect_documents
    from backend.signal_inputs import configured_inputs
    yield from configured_inputs()
    if os.getenv("SECTOR_RADAR_ENABLED", "1") == "1":
        from collectors.support_programs import collect_support_programs

        yield lambda: collect_support_programs(tracked_orders=sector.tracked_orders())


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
        for source in _sources(collect):
            try:
                for value in source():
                    try:
                        ingest(value)
                    except ValidationError as exc:
                        errors.append(f"Некорректный исходный документ: {exc.error_count()} ошибок валидации")
            except (ImportError, OSError) as exc:
                errors.append(str(exc))
            except ValueError:
                errors.append("Некорректный архив входных событий; проверьте формат и связь с источником")
        rules = load_rules()
        default_extract = registered_extractor_for_pass() if extract is None else None
        for key, record in _pending():
            try:
                if default_extract and record.metadata.get("document_type") == "support_program":
                    try:
                        sector.record_program(key, record)
                    except UnsupportedSupportProgram as exc:
                        sector.hold_source(record.source_url, str(exc))
                        store_candidate(key, record, Candidate(status="unverified", reason=str(exc)), rules)
                    processed += 1
                    continue
                if default_extract and record.metadata.get("document_type") in {"news_event", "structured_signal"}:
                    from backend.signal_inputs import extract_signal
                    result = extract_signal(record)
                else:
                    result = default_extract(legacy_document(record)) if default_extract else extract(key, record)
                new_publications, new_processed = store_candidate(key, record, result, rules)
                published += new_publications
                processed += new_processed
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
        published += sector.refresh_programs()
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
