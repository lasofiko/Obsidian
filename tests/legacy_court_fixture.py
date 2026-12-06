"""Seed the historical 0011 schema without running code that requires head."""
from psycopg.types.json import Jsonb

from backend.pipeline import build_event, event_id_for
from backend.processing import ingest, legacy_document
from backend.repositories.registry import engine
from backend.rules import load_rules


def seed_court_0011(record, candidate, *, published=False):
    """Represent the persisted result of a successful pre-0012 worker pass."""
    document = legacy_document(record)
    assert candidate.status == "verified" and candidate.evidence_matches(document)
    raw_id = ingest(record)
    event_id = event_id_for(candidate.event_key)
    data = Jsonb(candidate.model_dump(mode="json"))
    outcome = "published" if published else "no_matching_rule"
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == "0011"
        conn.exec_driver_sql(
            "INSERT INTO event_state(event_id,revision,winner_inn) VALUES (%s,%s,%s)",
            (event_id, candidate.revision, candidate.inn))
        conn.exec_driver_sql("""
            INSERT INTO candidate_results(source_name,document_id,document,candidate,outcome,document_digest)
            SELECT %s,%s,doc,%s,%s,sha256(convert_to(doc::text,'UTF8'))
            FROM (VALUES (%s::jsonb)) AS input(doc)
        """, (document.source.name, document.document_id, data, outcome,
              Jsonb(document.model_dump(mode="json"))))
        conn.exec_driver_sql("""
            INSERT INTO company_events(raw_record_id,event_key,revision,status,candidate,outcome)
            VALUES (%s,%s,%s,%s,%s,%s)
        """, (raw_id, candidate.event_key, candidate.revision, candidate.status, data, outcome))
        conn.exec_driver_sql("UPDATE raw_records SET processed_at=now() WHERE id=%s", (raw_id,))
        if published:
            event = build_event(document, candidate, load_rules())
            assert event is not None
            payload = event.model_dump(mode="json")
            conn.exec_driver_sql("INSERT INTO events(event_id,payload) VALUES (%s,%s)", (event_id, Jsonb(payload)))
            for trigger in payload["triggers"]:
                conn.exec_driver_sql("INSERT INTO triggers(event_id,rule_id,payload) VALUES (%s,%s,%s)",
                                     (event_id, trigger["rule_id"], Jsonb(trigger)))
            conn.exec_driver_sql("INSERT INTO event_sources(event_id,raw_record_id,evidence) VALUES (%s,%s,%s)",
                                 (event_id, raw_id, candidate.evidence))
            payload.update(event_date=candidate.event_date.isoformat() if candidate.event_date else None,
                           evidence=candidate.publication_evidence(document.source.url))
            conn.exec_driver_sql("INSERT INTO notifications(event_id,revision,kind,payload) VALUES (%s,%s,%s,%s)",
                                 (event_id, candidate.revision, outcome, Jsonb(payload)))
