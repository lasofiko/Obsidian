"""Recheck stored evidence without downloading documents or calling the model."""
import argparse
import hashlib
import json

from pydantic import ValidationError

from backend.database.events import _save_locked_result, notify
from backend.history_checks import historical_rejection
from backend.ml_integration import _extract_active_cancellation
from backend.models.contracts import Candidate
from backend.pipeline import event_id_for
from backend.processing import legacy_document
from backend.repositories.registry import engine
from shared.contracts import RawRecord


CHECKED_TYPES = ["construction_tender_won", "bankruptcy_filing",
                 "business_opening", "production_launch", "production_expansion"]


def _candidate(conn, row, doc):
    stored = row["candidate"]
    if not isinstance(stored, dict) or "status" not in stored:
        # Older queue adapters stored EventCandidate in company_events and the
        # corresponding normalized Candidate in candidate_results.
        stored = conn.exec_driver_sql("""
            SELECT candidate FROM candidate_results
            WHERE source_name=%s AND document_id=%s
              AND document_digest=sha256(convert_to((%s::jsonb)::text, 'UTF8'))
        """, (doc.source.name, doc.document_id, doc.model_dump_json())).scalar_one_or_none()
    try:
        return Candidate.model_validate(stored)
    except ValidationError:
        return None


def _plan(conn):
    active = conn.exec_driver_sql("""
        SELECT e.event_id, s.revision, e.payload,
               s.manually_resolved OR EXISTS (
                   SELECT FROM admin_reviews ar
                   WHERE ar.target='signal:' || e.event_id AND ar.revision=s.revision AND ar.action='keep'
               ) AS manually_reviewed
        FROM events e JOIN event_state s USING (event_id)
        WHERE e.payload->>'event_type'=ANY(%s) ORDER BY e.event_id
    """, (CHECKED_TYPES,)).mappings().all()
    events = {row["event_id"]: row for row in active}
    cancellations = conn.exec_driver_sql("""
        SELECT r.id, r.payload FROM raw_records r JOIN company_events ce ON ce.raw_record_id=r.id
        WHERE r.processed_at IS NOT NULL AND ce.status='unverified'
          AND r.payload#>>'{metadata,protocol,kind}'='cancellation'
        ORDER BY r.id
    """).mappings().all()
    actions, changes, cancelled_ids = [], {}, set()
    for row in cancellations:
        record = RawRecord.model_validate(row["payload"])
        doc = legacy_document(record)
        result = _extract_active_cancellation(doc)
        if result is None or result.status != "cancelled":
            continue
        event_id = event_id_for(result.event_key)
        event = events.get(event_id)
        if event is None or event_id in cancelled_ids or result.revision != event["revision"] + 1:
            continue
        actions.append(dict(kind="cancel", event_id=event_id, revision=result.revision,
                            document_ids=[row["id"]], reason=result.reason))
        changes[event_id] = [(row["id"], doc, result)]
        cancelled_ids.add(event_id)

    evidence = conn.exec_driver_sql("""
        SELECT es.event_id, r.id, r.payload, ce.candidate
        FROM event_sources es JOIN raw_records r ON r.id=es.raw_record_id
        JOIN company_events ce ON ce.raw_record_id=r.id
        JOIN event_state s USING (event_id)
        WHERE es.event_id=ANY(%s) AND ce.revision=s.revision
        ORDER BY es.event_id, r.id
    """, (list(events),)).mappings()
    sources, rejected = {}, {}
    for row in evidence:
        event_id = row["event_id"]
        sources[event_id] = sources.get(event_id, 0) + 1
        record = RawRecord.model_validate(row["payload"])
        doc = legacy_document(record)
        candidate = _candidate(conn, row, doc)
        payload = events[event_id]["payload"]
        if (candidate is not None and candidate.status == "verified" and candidate.inn == payload["inn"]
                and candidate.event_type == payload["event_type"]
                and candidate.revision == events[event_id]["revision"]
                and event_id_for(candidate.event_key) == event_id and candidate.evidence_matches(doc)
                and (reason := historical_rejection(candidate, record))):
            rejected.setdefault(event_id, []).append((
                row["id"], doc, candidate.model_copy(update={"status": "unverified", "reason": reason}),
            ))
    for event_id, candidates in rejected.items():
        # A surviving or inconclusive source must still be reviewed before withdrawing the card.
        if (len(candidates) != sources[event_id] or event_id in cancelled_ids
                or events[event_id]["manually_reviewed"]):
            continue
        ids = [row[0] for row in candidates]
        reason = " ".join(dict.fromkeys(row[2].reason for row in candidates))
        actions.append(dict(kind="withdraw", event_id=event_id, revision=events[event_id]["revision"],
                            document_ids=ids, reason=reason))
        changes[event_id] = candidates
    return actions, changes, {
        "active_events_checked": len(active), "active_events_without_current_source": len(events.keys() - sources.keys()),
        "current_sources_checked": sum(sources.values()), "historical_cancellations_checked": len(cancellations),
        "events_requiring_review": len(rejected.keys() - changes.keys()),
    }


def revalidate_history(*, apply_checksum=None):
    with engine.begin() as conn:
        if apply_checksum is None:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        if not conn.exec_driver_sql("SELECT pg_try_advisory_xact_lock(6247981)").scalar_one():
            raise RuntimeError("Очередь занята. Повторите после завершения прохода worker.")
        if apply_checksum is not None:
            conn.exec_driver_sql("""
                SELECT s.event_id FROM event_state s JOIN events e USING (event_id)
                WHERE e.payload->>'event_type'=ANY(%s) ORDER BY s.event_id FOR UPDATE OF s
            """, (CHECKED_TYPES,)).all()
        actions, changes, stats = _plan(conn)
        checksum = hashlib.sha256(json.dumps(actions, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if apply_checksum is not None:
            if checksum != apply_checksum:
                raise ValueError("План перепроверки изменился. Сформируйте и проверьте его заново.")
            for action in actions:
                event_id, revision = action["event_id"], action["revision"]
                if action["kind"] == "withdraw":
                    conn.exec_driver_sql("UPDATE event_state SET winner_inn=NULL WHERE event_id=%s", (event_id,))
                    conn.exec_driver_sql("DELETE FROM events WHERE event_id=%s", (event_id,))
                    notify(conn, event_id, revision, "revalidation_withdrawn",
                           {"reason": action["reason"], "raw_record_ids": action["document_ids"]})
                for raw_id, doc, result in changes[event_id]:
                    _save_locked_result(conn, doc, result, None, raw_id, None, mark_processed=False)
        return {**stats, "checksum": checksum, "actions": actions,
                "applied": len(actions) if apply_checksum is not None else 0}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply-checksum", help="Apply the matching plan printed by a previous run")
    args = parser.parse_args()
    print(json.dumps(revalidate_history(apply_checksum=args.apply_checksum), ensure_ascii=False, indent=2))
