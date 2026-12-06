"""Moderation of stored documents and published signal revisions."""
from pydantic import ValidationError

from backend.database.events import apply_revision, notify
from backend.models.contracts import Candidate, RawDocument
from backend.pipeline import build_event, event_id_for
from backend.repositories.registry import engine
from backend.rules import load_rules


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
    document = RawDocument.model_validate(document_data)
    if not candidate.evidence_matches(document):
        raise ReviewChanged("Цитата отсутствует в исходном документе.")
    event = build_event(document, candidate, load_rules())
    if not event:
        raise ReviewChanged("Для события не сработало ни одно правило. Оно не опубликовано.")
    outcome = apply_revision(conn, candidate, event, moderated=True)
    if outcome != "review_published":
        raise ReviewChanged("Сигнал изменился во время проверки. Обновите очередь.")
    conn.exec_driver_sql("""
        INSERT INTO event_sources(event_id,raw_record_id,evidence)
        SELECT %s,id,%s FROM raw_records
        WHERE source=%s AND source_record_id=%s AND payload->>'text'=%s AND payload->>'source_url'=%s
        ORDER BY id DESC LIMIT 1 ON CONFLICT DO NOTHING
    """, (event_id, candidate.evidence, document.source.name, document.document_id,
          document.text, str(document.source.url)))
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
