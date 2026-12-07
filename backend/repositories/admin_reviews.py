"""Moderation of stored documents and published signal revisions."""
from pydantic import ValidationError
from psycopg.types.json import Jsonb

from backend.database.events import apply_revision, notify
from backend.models.contracts import Candidate, RawDocument
from backend.repositories.documents import mark_processed, save_raw_batch
from backend.pipeline import build_event, event_id_for
from backend.repositories.registry import engine
from backend.rules import load_rules
from shared.contracts import RawRecord


class ReviewChanged(Exception):
    """Refresh the queue before recording another decision."""


_CANDIDATES = """
    SELECT encode(c.document_digest, 'hex') AS reference, c.document_id, c.processed_at,
           c.document->'source' AS source, c.candidate,
           CASE WHEN s.winner_conflict THEN 'winner_conflict' ELSE c.outcome END AS outcome,
           co.payload AS company, last.action AS last_action
    FROM candidate_results c
    LEFT JOIN event_state s ON s.event_id=encode(sha256(convert_to(c.candidate->>'event_key','UTF8')), 'hex')
        AND s.revision=(c.candidate->>'revision')::bigint
    LEFT JOIN companies co ON co.inn=c.candidate->>'inn'
    LEFT JOIN LATERAL (
        SELECT action FROM admin_reviews
        WHERE target='candidate:' || encode(c.document_digest,'hex')
          AND revision IS NOT DISTINCT FROM (c.candidate->>'revision')::bigint
        ORDER BY created_at DESC, id DESC LIMIT 1
    ) last ON true
    WHERE (c.candidate->>'status'='unverified' OR c.outcome='admin_hold' OR
           (c.candidate->>'status'='verified' AND s.winner_conflict))
      AND (last.action IS NULL OR last.action='hold')
      AND NOT EXISTS (
          SELECT 1 FROM candidate_results newer
          WHERE newer.source_name=c.source_name AND newer.document_id=c.document_id
            AND newer.processed_at>c.processed_at
      )
"""

_SIGNALS = """
    SELECT e.event_id, s.revision, e.payload AS event, last.action AS last_action,
           proof.payload->'evidence' AS evidence
    FROM events e JOIN event_state s USING(event_id)
    LEFT JOIN LATERAL (
        SELECT action FROM admin_reviews
        WHERE target='signal:' || e.event_id AND revision=s.revision
        ORDER BY created_at DESC, id DESC LIMIT 1
    ) last ON true
    LEFT JOIN LATERAL (
        SELECT payload FROM notifications WHERE event_id=e.event_id AND revision=s.revision
            AND kind IN ('published','updated','review_published')
        ORDER BY id DESC LIMIT 1
    ) proof ON true
"""


def list_reviews(view, limit, offset):
    with engine.connect() as conn:
        if view == "queue":
            query = _CANDIDATES + " ORDER BY c.processed_at DESC, c.document_digest"
        elif view == "signals":
            query = _SIGNALS + " ORDER BY e.created_at DESC, e.event_id"
        else:
            query = "SELECT * FROM admin_reviews ORDER BY created_at DESC, id DESC"
        return [dict(row) for row in conn.exec_driver_sql(
            query + " LIMIT %s OFFSET %s", (limit, offset)).mappings()]


def quality_summary():
    """Aggregate the latest decision for each source document without returning evidence text."""
    from sqlalchemy import text

    from backend.pipeline_monitor import queue_status
    from backend.repositories.recommendations import RANKING, ranking_params

    parameters, _, _ = ranking_params(None)
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn, conn.begin():
        counts = conn.exec_driver_sql("""
            WITH latest AS (
                SELECT DISTINCT ON (source_name, document_id) candidate, outcome
                FROM candidate_results ORDER BY source_name, document_id, processed_at DESC, document_digest
            ), outcomes AS (
                SELECT outcome, count(*) AS total FROM latest GROUP BY outcome
            )
            SELECT count(*) AS evaluated_documents,
                count(*) FILTER (WHERE latest.candidate->>'status'='verified' AND company.inn IS NOT NULL)
                    AS matched_verified_documents,
                count(*) FILTER (WHERE coalesce(latest.candidate->>'event_type','') IN ('','unknown','unclassified'))
                    AS unclassified_documents,
                (SELECT coalesce(jsonb_object_agg(outcome,total),'{}'::jsonb) FROM outcomes) AS outcomes,
                (SELECT count(*) FROM (""" + _CANDIDATES + """) review_queue) AS waiting_for_review,
                (SELECT count(*) FROM visible_events) AS visible_events
            FROM latest LEFT JOIN companies company ON company.inn=latest.candidate->>'inn'
        """).mappings().one()
        eligible = conn.scalar(text(RANKING + "SELECT count(*) FROM candidates WHERE eligible"), parameters)
        return {**counts, "eligible_recommendations": eligible, "queue": queue_status(conn)}


def _lock_state(conn, event_id):
    conn.exec_driver_sql(
        "INSERT INTO event_state(event_id) VALUES (%s) ON CONFLICT DO NOTHING", (event_id,))
    return conn.exec_driver_sql(
        "SELECT revision, winner_conflict, manually_resolved FROM event_state WHERE event_id=%s FOR UPDATE",
        (event_id,),
    ).one()


def _approve(conn, reference, row, comment):
    proposed = row["candidate"]
    company = row["company"]
    if not company:
        raise ReviewChanged("ИНН не найден в реестре МСП.")
    try:
        candidate = Candidate.model_validate(
            {**proposed, "status": "verified", "reason": comment, "company_name": company["name"]})
    except ValidationError as exc:
        raise ReviewChanged("Для публикации нужны ИНН, тип события, описание и цитата из документа.") from exc
    event_id = event_id_for(candidate.event_key)
    revision, disputed, resolved = _lock_state(conn, event_id)
    if candidate.revision < revision or (candidate.revision == revision and (not disputed or resolved)):
        raise ReviewChanged("Ревизия сигнала изменилась. Обновите очередь.")
    document_data = conn.exec_driver_sql(
        "SELECT document FROM candidate_results WHERE document_digest=decode(%s,'hex')", (reference,)
    ).scalar_one()
    try:
        document = RawDocument.model_validate(document_data)
        if not candidate.evidence_matches(document):
            raise ReviewChanged("Цитата отсутствует в исходном документе.")
        raw = RawRecord(source=document.source.name, source_url=document.source.url,
                        source_record_id=document.document_id, text=document.text,
                        metadata=document_data.get("metadata", {}), published_at=document_data.get("published_at"))
    except ValidationError as exc:
        raise ReviewChanged("Архив исходного документа повреждён.") from exc
    event = build_event(document, candidate, load_rules())
    if not event:
        raise ReviewChanged("Для события не сработало ни одно правило. Оно не опубликовано.")
    source_key = (raw.source, raw.source_record_id, raw.text, str(raw.source_url),
                  Jsonb(raw.metadata), raw.published_at)
    lookup = """
        SELECT id, processed_at FROM raw_records
        WHERE source=%s AND source_record_id=%s AND payload->>'text'=%s AND payload->>'source_url'=%s
          AND coalesce(payload->'metadata','{}'::jsonb)=%s
          AND (%s::timestamptz IS NULL OR payload->>'published_at'=%s)
        ORDER BY id DESC LIMIT 1 FOR UPDATE
    """
    lookup_key = (*source_key, raw.model_dump(mode="json")["published_at"])
    record = conn.exec_driver_sql(lookup, lookup_key).one_or_none()
    inserted = False
    if record is None:
        # Legacy imports stored the original only in candidate_results.
        inserted = save_raw_batch(conn, [raw]) == 1
        record = conn.exec_driver_sql(lookup, lookup_key).one()
    raw_id, processed_at = record
    if processed_at is None and not inserted:
        raise ReviewChanged("Исходный документ уже поставлен на повтор. Дождитесь проверки.")
    outcome = apply_revision(conn, candidate, event, raw_id, moderated=True)
    if outcome != "review_published":
        raise ReviewChanged("Сигнал изменился во время проверки. Обновите очередь.")
    payload = Jsonb(candidate.model_dump(mode="json"))
    conn.exec_driver_sql("""
        INSERT INTO company_events(raw_record_id,event_key,revision,status,candidate,outcome)
        VALUES (%s,%s,%s,'verified',%s,%s)
        ON CONFLICT(raw_record_id) DO UPDATE SET event_key=EXCLUDED.event_key, revision=EXCLUDED.revision,
            status=EXCLUDED.status, candidate=EXCLUDED.candidate, outcome=EXCLUDED.outcome
    """, (raw_id, candidate.event_key, candidate.revision, payload, outcome))
    conn.exec_driver_sql("""
        UPDATE candidate_results SET candidate=%s,outcome=%s
        WHERE document_digest=decode(%s,'hex') AND source_name=%s AND document_id=%s
    """, (payload, outcome, reference, raw.source, raw.source_record_id))
    conn.exec_driver_sql("""
        INSERT INTO event_sources(event_id,raw_record_id,evidence)
        VALUES (%s,%s,%s) ON CONFLICT DO NOTHING
    """, (event_id, raw_id, candidate.evidence))
    if inserted:
        mark_processed(conn, raw_id)
    return outcome


def _review_candidate(conn, reference, value):
    row = conn.exec_driver_sql(
        _CANDIDATES + " AND c.document_digest=decode(%s,'hex')", (reference,)
    ).mappings().one_or_none()
    if row is None or row["processed_at"] != value.processed_at:
        raise ReviewChanged("Кандидат изменился или уже проверен. Обновите очередь.")
    candidate = row["candidate"]
    outcome = _approve(conn, reference, row, value.comment) if value.action == "approve" else value.action
    title = candidate.get("company_name") or (row["source"] or {}).get("name") or row["document_id"]
    return title, candidate.get("revision"), outcome


def _review_signal(conn, event_id, value):
    revision, _, _ = _lock_state(conn, event_id)
    row = conn.exec_driver_sql(_SIGNALS + " WHERE e.event_id=%s", (event_id,)).mappings().one_or_none()
    if row is None or revision != value.revision or (row["last_action"] == "keep" and value.action != "withdraw"):
        raise ReviewChanged("Сигнал изменился или уже проверен. Обновите список.")
    event = row["event"]
    outcome = value.action
    if value.action == "withdraw":
        conn.exec_driver_sql(
            "UPDATE event_state SET winner_inn=NULL, manually_resolved=true WHERE event_id=%s", (event_id,))
        conn.exec_driver_sql("DELETE FROM events WHERE event_id=%s", (event_id,))
        outcome = "review_withdrawn"
        notify(conn, event_id, revision, outcome, {"company_name": event["company_name"], "reason": value.comment})
    return event["company_name"], revision, outcome


def record_review(kind, reference, value, actor):
    target = f"{kind}:{reference}"
    with engine.begin() as conn:
        # The worker holds this lock for a complete pass, including pending cancellations.
        if not conn.exec_driver_sql("SELECT pg_try_advisory_xact_lock(6247981)").scalar():
            raise ReviewChanged("Обрабатываются новые документы. Повторите сохранение через несколько секунд.")
        prior = conn.exec_driver_sql(
            "SELECT actor_id,target,action,comment,outcome FROM admin_reviews WHERE id=%s", (value.request_id,)
        ).one_or_none()
        if prior:
            if tuple(prior[:4]) != (actor["id"], target, value.action, value.comment):
                raise ReviewChanged("Этот запрос уже использован для другого решения.")
            return prior.outcome
        if kind == "candidate":
            title, revision, outcome = _review_candidate(conn, reference, value)
        else:
            title, revision, outcome = _review_signal(conn, reference, value)
        conn.exec_driver_sql("""
            INSERT INTO admin_reviews(id,actor_id,actor_name,target,revision,title,action,comment,outcome)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (value.request_id, actor["id"], actor["name"], target, revision, title,
              value.action, value.comment, outcome))
        return outcome
