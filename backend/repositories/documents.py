import hashlib
import json

from sqlalchemy import text

from backend.repositories.registry import engine
from shared.contracts import RawRecord


def save_raw_record(record: RawRecord) -> int:
    content = record.model_dump(mode="json", exclude={"collected_at"})
    digest = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
    with engine.begin() as conn:
        return conn.execute(text("""
            INSERT INTO raw_records(source, source_record_id, digest, payload)
            VALUES (:source, :source_id, :digest, CAST(:payload AS jsonb))
            ON CONFLICT(source, source_record_id, digest) DO UPDATE SET digest=excluded.digest
            RETURNING id
        """), dict(source=record.source, source_id=record.source_record_id,
                   digest=digest, payload=record.model_dump_json())).scalar_one()


def pending_records(limit=100, after=0):
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT id,payload FROM raw_records WHERE processed_at IS NULL AND id > :after "
                                 "ORDER BY id LIMIT :limit"), {"limit": limit, "after": after})
        return [(key, RawRecord.model_validate(payload)) for key, payload in rows]
