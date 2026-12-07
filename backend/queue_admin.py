"""List quarantined documents or replay a single delayed/quarantined document."""
import argparse
import json

from sqlalchemy import text

from backend.repositories.documents import requeue_document, requeue_unverified_document
from backend.repositories.registry import engine


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cli = parser.add_subparsers(dest="action", required=True)
    view = cli.add_parser("list")
    view.add_argument("--after", type=int, default=0)
    trace = cli.add_parser("show")
    trace.add_argument("id", type=int)
    retry = cli.add_parser("retry")
    retry.add_argument("id", type=int)
    review_retry = cli.add_parser("review-retry")
    review_retry.add_argument("id", type=int)
    args = parser.parse_args()
    if args.action in {"retry", "review-retry"}:
        replay = requeue_document if args.action == "retry" else requeue_unverified_document
        replayed = replay(args.id)
        print(json.dumps({"raw_record_id": args.id, "requeued": replayed}))
        return 0 if replayed else 1
    with engine.connect() as conn:
        if args.action == "show":
            row = conn.execute(text("""
                SELECT r.id, r.source, r.source_record_id, r.enqueued_at, r.processed_at,
                       r.processing_attempts, r.processing_failures, r.next_attempt_at, r.dead_lettered_at,
                       r.last_processing_error, ce.status, ce.outcome, ce.event_key,
                       ARRAY(SELECT s.event_id FROM event_sources s WHERE s.raw_record_id=r.id) AS events,
                       ARRAY(SELECT s.event_id FROM event_sources s JOIN recommendation_events re USING(event_id)
                             WHERE s.raw_record_id=r.id) AS recommendations
                FROM raw_records r LEFT JOIN company_events ce ON ce.raw_record_id=r.id WHERE r.id=:key
            """), {"key": args.id}).mappings().one_or_none()
            print(json.dumps(dict(row) if row else None, default=str, ensure_ascii=False))
            return 0 if row else 1
        rows = conn.execute(text("""
            SELECT id, source, source_record_id, processing_attempts, dead_lettered_at, last_processing_error
            FROM raw_records WHERE processed_at IS NULL AND dead_lettered_at IS NOT NULL AND id > :after
            ORDER BY id LIMIT 100
        """), {"after": args.after}).mappings()
        print(json.dumps([dict(row) for row in rows], default=str, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
