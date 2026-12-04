"""Постоянная очередь worker и ручного запуска."""
from sqlalchemy import text

from backend.database.events import save_result
from backend.models.contracts import Candidate, RawDocument
from backend.pipeline import build_event
from backend.repositories.documents import pending_records, save_raw_record
from backend.repositories.registry import engine, get_company_by_inn
from backend.rules import load_rules
from shared.contracts import EventCandidate, RawRecord


def legacy_document(record):
    return RawDocument(document_id=record.source_record_id, text=record.text,
                       source={"name": record.source, "url": record.source_url})


def ingest(value):
    if isinstance(value, RawRecord) or isinstance(value, dict) and "source_record_id" in value:
        return save_raw_record(RawRecord.model_validate(value))
    doc = RawDocument.model_validate(value)
    return save_raw_record(RawRecord(source=doc.source.name, source_url=doc.source.url,
                                     source_record_id=doc.document_id, text=doc.text))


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
                      company_name=result.company_name, description=result.description, evidence=quote)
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
        yield from batch
        after = batch[-1][0]


def process_queue(collect=None, extract=None):
    """extract(id, RawRecord) для нового контракта; текущий ML принимает RawDocument."""
    with engine.connect() as lock:
        if not lock.scalar(text("SELECT pg_try_advisory_lock(6247981)")):
            return {"state": "busy"}
        try:
            return _run(collect, extract)
        finally:
            lock.execute(text("SELECT pg_advisory_unlock(6247981)"))


def _run(collect, extract):
    with engine.begin() as conn:
        run_id = conn.scalar(text("INSERT INTO pipeline_runs DEFAULT VALUES RETURNING id"))
    processed = published = 0
    errors = []
    try:
        try:
            if collect is None:
                from collectors.tenders import collect_documents as collect
            for value in collect():
                ingest(value)
        except (ImportError, OSError) as exc:
            errors.append(str(exc))
        rules = load_rules()
        for key, record in _pending():
            try:
                if extract is None:
                    from ml.extractor import extract_candidate
                    result = extract_candidate(legacy_document(record))
                else:
                    result = extract(key, record)
                published += store_candidate(key, record, result, rules)
                processed += 1
            except ImportError as exc:
                errors.append(str(exc))
                break
            except Exception as exc:
                errors.append(f"raw_record {key}: {exc}")
    except Exception as exc:
        errors.append(str(exc))
    finally:
        with engine.begin() as conn:
            conn.execute(text("UPDATE pipeline_runs SET finished_at=now(),processed=:processed,"
                              "published=:published,error=:error WHERE id=:id"),
                         dict(id=run_id, processed=processed, published=published,
                              error="\n".join(errors) or None))
    return dict(id=run_id, state="error" if errors else "finished", processed=processed,
                published=published, errors=errors)
