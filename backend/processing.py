"""Постоянная очередь worker и ручного запуска."""
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from itertools import groupby, islice
from time import monotonic

from pydantic import AwareDatetime, JsonValue, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from backend.database.events import save_queue_result
from backend.ml_integration import (
    ModelDeferred, ModelGatewayUnavailable, ModelRateLimited, cancellation_target_for_final,
    extract_cancellation_for_final, registered_extractor_for_pass,
)
from backend.models.contracts import PRIMARY_EVIDENCE_KINDS, Candidate, RawDocument
from backend.pipeline import build_event
from backend.repositories import documents, sector
from backend.repositories.documents import later_cancellations, pending_records, save_raw_record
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


def store_candidate(key, record, result, rules, *, run_id, hold_source_reason=None):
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
        candidate = candidate.model_copy(update={"status": "unverified", "reason": "Цитата отсутствует в документе",
                                                 "evidence": None, "evidence_items": []})
    if candidate.status == "verified" and get_company_by_inn(candidate.inn) is None:
        candidate = candidate.model_copy(update={"status": "unverified", "reason": "ИНН не найден в реестре МСП"})
    if detail is not None:
        if candidate.status == "unverified" and detail["verification"] == "verified":
            detail.update(verification=candidate.status, reason=candidate.reason)
        detail["evidence_items"] = candidate.publication_evidence(doc.source.url)
    cancellations = []
    target = cancellation_target_for_final(doc, candidate)
    if target is not None:
        for raw_id, cancellation in later_cancellations(target.purchase_number, record.published_at):
            cancellation_doc = legacy_document(cancellation)
            cancellation_candidate = extract_cancellation_for_final(cancellation_doc, target)
            if cancellation_candidate is not None:
                cancellations.append((raw_id, cancellation_doc, cancellation_candidate))
    return save_queue_result(doc, candidate, build_event(doc, candidate, rules), key, detail, cancellations,
                             run_id=run_id, hold_source_reason=hold_source_reason)


def _pending():
    after = 0
    through = documents.last_record_id()
    while batch := pending_records(after=after, through=through):
        if after == 0 and not registry_ready():
            raise WaitingForRegistry
        yield from batch
        after = batch[-1][0]


def process_queue(collect=None, extract=None):
    """Process durable records. Explicit imports may supply collect and a custom extractor."""
    # A caller-supplied import does not hold the processing lock during acquisition.
    errors = collect_into_queue(collect)[1] if collect is not None else []
    with engine.begin() as lock:
        if not lock.scalar(text("SELECT pg_try_advisory_xact_lock(6247981)")):
            return {"state": "busy"}
        return _run(extract, errors)


def collect_into_queue(source):
    errors = []
    count = 0
    try:
        for value in source():
            try:
                ingest(value)
                count += 1
            except ValidationError as exc:
                errors.append(f"Некорректный исходный документ: {exc.error_count()} ошибок валидации")
    except (ImportError, OSError, ValueError) as exc:
        # External exceptions can embed credentials and document contents.
        errors.append(f"Ошибка сбора источника ({type(exc).__name__})")
    return count, errors


LOCAL_SIGNAL_TYPES = {"news_event", "structured_signal"}


def _local_signal(payload):
    if not isinstance(payload, dict) or not isinstance(metadata := payload.get("metadata"), dict):
        return False
    return metadata.get("document_type") in LOCAL_SIGNAL_TYPES


def _extract_local(record):
    from backend.signal_inputs import extract_signal

    return extract_signal(record)


def _reserve(run_id, key, payload, executor=None):
    attempt = documents.start_attempt(key, run_id)
    if attempt is None:
        return None
    start = monotonic()
    try:
        record = RawRecord.model_validate(payload)
    except ValidationError:
        return key, attempt, start, None, None
    future = executor.submit(_extract_local, record) if executor else None
    return key, attempt, start, record, future


def _attempts(run_id, parallelism, executor):
    # Keep one ordered writer. The pool is exclusively for read-only validation of local signals.
    for can_overlap, rows in groupby(_pending(), key=lambda row: executor is not None and _local_signal(row[1])):
        width = parallelism if can_overlap else 1
        while batch := list(islice(rows, width)):
            reserved = [_reserve(run_id, key, payload, executor if can_overlap else None) for key, payload in batch]
            yield from (row for row in reserved if row is not None)


def _process_record(run_id, key, record, extract, default_extract, rules, future=None):
    document_type = record.metadata.get("document_type")
    if default_extract and document_type == "support_program":
        try:
            return 0, sector.record_program(key, record, run_id)
        except UnsupportedSupportProgram as exc:
            return store_candidate(key, record, Candidate(status="unverified", reason=str(exc)), rules,
                                   run_id=run_id, hold_source_reason=str(exc))
    if future is not None:
        result = future.result()
    elif default_extract and document_type in LOCAL_SIGNAL_TYPES:
        result = _extract_local(record)
    else:
        result = default_extract(legacy_document(record)) if default_extract else extract(key, record)
    return store_candidate(key, record, result, rules, run_id=run_id)


def _log_document(run_id, key, attempt, outcome, start, error=None):
    logger.info("%s", json.dumps(dict(event="document_processing", run_id=run_id, raw_record_id=key,
                                      attempt=attempt, outcome=outcome, error=error,
                                      duration_ms=round((monotonic() - start) * 1000))))


def _run(extract, errors):
    with engine.begin() as conn:
        # Holding the worker lock means an unfinished earlier run lost its process.
        recovered = documents.recover_attempts(conn)
        conn.execute(text("UPDATE pipeline_runs SET finished_at=now(),error=:error WHERE finished_at IS NULL"),
                     {"error": "Проход прерван до записи итога. Очередь проверяется повторно."})
        run_id = conn.scalar(text("INSERT INTO pipeline_runs DEFAULT VALUES RETURNING id"))
    processed = published = 0
    waiting = False
    if recovered:
        logger.warning("%s", json.dumps(dict(event="worker_recovered", run_id=run_id, attempts=recovered)))
    try:
        rules = load_rules()
        default_extract = registered_extractor_for_pass(deferred=documents.model_in_cooldown()) if extract is None else None
        parallelism = int(os.getenv("QUEUE_LOCAL_PARALLELISM", "1")) if default_extract else 1
        if not 1 <= parallelism <= 4:
            raise ValueError("QUEUE_LOCAL_PARALLELISM должен быть между 1 и 4")
        pool = ThreadPoolExecutor(max_workers=parallelism) if parallelism > 1 else nullcontext()
        with pool as executor:
            for key, attempt, start, record, future in _attempts(run_id, parallelism, executor):
                outcome, error = "processed", None
                if record is None:
                    error, outcome = "invalid_payload", "dead_letter"
                    documents.fail_attempt(key, attempt, error, run_id=run_id, permanent=True)
                    errors.append(f"raw_record {key}: Некорректный сохранённый документ")
                else:
                    try:
                        new_publications, new_processed = _process_record(run_id, key, record, extract, default_extract, rules, future)
                        published += new_publications
                        processed += new_processed
                        if new_publications:
                            outcome = "published"
                    except OperationalError:
                        raise
                    except ModelDeferred:
                        documents.defer_attempt(key, run_id=run_id)
                        outcome = "deferred"
                    except (ModelRateLimited, ModelGatewayUnavailable) as exc:
                        error, outcome = type(exc).__name__, "deferred"
                        documents.defer_attempt(key, run_id=run_id, retry_after=getattr(exc, "retry_after", None), error=error)
                        errors.append(f"raw_record {key}: Ошибка шлюза модели ({error})")
                    except Exception as exc:
                        error = type(exc).__name__
                        documents.fail_attempt(key, attempt, error, run_id=run_id)
                        outcome = "dead_letter" if attempt >= documents.MAX_ATTEMPTS else "retry"
                        errors.append(f"raw_record {key}: Временная ошибка ML или сохранения ({error})")
                _log_document(run_id, key, attempt, outcome, start, error)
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
                                  "published=:published,error=:error,waiting_for_registry=:waiting WHERE id=:id AND finished_at IS NULL"),
                             dict(id=run_id, processed=processed, published=published,
                                  waiting=waiting, error="\n".join(errors) or None))
        except OperationalError:
            logger.error("Не удалось сохранить итог прохода %s", run_id)
            raise
    state = "error" if errors else "waiting_for_registry" if waiting else "finished"
    return dict(id=run_id, state=state, processed=processed,
                published=published, errors=errors)
