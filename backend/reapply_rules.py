"""Re-evaluate stored verified candidates without downloading or invoking ML.

Dry-run by default; --apply is an explicit operator action on the configured database.
No cancellation, winner conflict or older revision can be republished here.
"""
import argparse

from psycopg.types.json import Jsonb

from backend.database.events import notify
from backend.models.contracts import Candidate, RawDocument
from backend.pipeline import build_event
from backend.repositories.registry import engine
from backend.rules import load_rules


def reapply_rules(*, apply=False):
    rules = load_rules()
    changed = published = unchanged = 0
    with engine.begin() as conn:
        if not conn.exec_driver_sql("SELECT pg_try_advisory_xact_lock(6247981)").scalar():
            return {"state": "busy"}
        candidates = conn.exec_driver_sql("""
            SELECT DISTINCT ON (s.event_id) s.event_id, s.revision, c.document, c.candidate
            FROM candidate_results c JOIN event_state s ON
              s.event_id=encode(sha256(convert_to(c.candidate->>'event_key','UTF8')), 'hex')
            WHERE c.candidate->>'status'='verified' AND NOT s.winner_conflict
              AND c.candidate->>'inn'=s.winner_inn AND (c.candidate->>'revision')::bigint=s.revision
              AND c.outcome IN ('published','updated','unchanged','already_processed','no_matching_rule')
            ORDER BY s.event_id,c.processed_at DESC,c.source_name,c.document_id
        """).all()
        for event_id, revision, document_data, candidate_data in candidates:
            candidate = Candidate.model_validate(candidate_data)
            document = RawDocument.model_validate(document_data)
            if not candidate.evidence_matches(document):
                continue
            # Recheck under the same row lock as normal processing.
            revision_now, winner, conflict = conn.exec_driver_sql(
                "SELECT revision,winner_inn,winner_conflict FROM event_state WHERE event_id=%s FOR UPDATE",
                (event_id,)).one()
            if conflict or revision_now != revision or winner != candidate.inn:
                continue
            event = build_event(document, candidate, rules)
            if event is None:
                continue
            possible = event.model_dump(mode="json")
            previous = conn.exec_driver_sql("SELECT payload FROM events WHERE event_id=%s", (event_id,)).scalar()
            result = {**previous, "triggers": possible["triggers"]} if previous else possible
            if previous == result:
                unchanged += 1
                continue
            changed += 1
            published += previous is None
            if not apply:
                continue
            conn.exec_driver_sql(
                "INSERT INTO events(event_id,payload) VALUES (%s,%s) ON CONFLICT(event_id) "
                "DO UPDATE SET payload=EXCLUDED.payload", (event_id, Jsonb(result)))
            conn.exec_driver_sql("DELETE FROM triggers WHERE event_id=%s", (event_id,))
            conn.exec_driver_sql("INSERT INTO triggers(event_id,rule_id,payload) VALUES (%s,%s,%s)",
                                 [(event_id, t["rule_id"], Jsonb(t)) for t in result["triggers"]])
            if previous is None:
                conn.exec_driver_sql("""
                    INSERT INTO event_sources(event_id,raw_record_id,evidence)
                    SELECT %s, ce.raw_record_id, %s FROM company_events ce JOIN raw_records r ON r.id=ce.raw_record_id
                    WHERE ce.event_key=%s AND ce.revision=%s AND ce.status='verified'
                      AND strpos(r.payload->>'text', %s)>0
                    ON CONFLICT DO NOTHING
                """, (event_id, candidate.evidence, candidate.event_key, revision, candidate.evidence))
            if not conn.exec_driver_sql(
                "SELECT EXISTS(SELECT 1 FROM notifications WHERE event_id=%s AND revision=%s AND kind='rules_reapplied')",
                (event_id, revision)).scalar():
                notify(conn, event_id, revision, "rules_reapplied", result)
    return {"state": "applied" if apply else "dry-run", "changed": changed,
            "new_cards": published, "unchanged": unchanged}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Write changes to the configured database")
    print(reapply_rules(apply=parser.parse_args().apply))
