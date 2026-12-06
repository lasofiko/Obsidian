"""Materialize preliminary sector matches and publish a single notice per selection."""
from datetime import datetime, timezone
from hashlib import sha256

from psycopg.types.json import Jsonb
from pydantic import TypeAdapter
from sqlalchemy import text

from backend.database.events import notify
from backend.repositories.registry import REGISTRY_WRITE_LOCK, engine
from backend.repositories.risk_context import enrich_events
from backend.rules import load_catalog
from ml.support_program import SupportProgram, UnsupportedSupportProgram, assess_support_company, extract_support_program
from shared.contracts import Company

PROGRAM = TypeAdapter(SupportProgram)
def _product():
    rule = next(rule for rule in load_catalog().rules if rule.id == "industry_support_financing")
    return "Обсудить " + rule.product[:1].lower() + rule.product[1:]


def current_time():
    return datetime.now(timezone.utc)


def tracked_orders():
    with engine.connect() as conn:
        return conn.exec_driver_sql(
            "SELECT program->>'order_number' FROM sector_programs WHERE stage <> 'closed'"
        ).scalars().all()


def _terms(program):
    return PROGRAM.dump_python(program, mode="json", exclude={"evidence"})


def _record_amendment(raw_id, record, metadata):
    from ml.support_program import assess_support_amendment

    targets = metadata.get("applies_to")
    if not isinstance(targets, list) or not targets or not all(isinstance(n, str) for n in targets):
        raise UnsupportedSupportProgram("В поправке не указан исходный приказ")
    with engine.begin() as conn:
        for number in set(targets):
            status, reason = assess_support_amendment(record, number)
            key = sha256(f"mos:grant:{number}".encode()).hexdigest()
            conn.exec_driver_sql("""
                INSERT INTO sector_amendments VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING
            """, (key, raw_id, status, reason))
            if status == "requires_review":
                conn.exec_driver_sql("UPDATE sector_programs SET reason=%s WHERE program_id=%s AND reason IS NULL",
                                     (reason, key))
        conn.exec_driver_sql("UPDATE raw_records SET processed_at=now() WHERE id=%s", (raw_id,))


def record_program(raw_id, record):
    metadata = record.metadata.get("support_program")
    if isinstance(metadata, dict) and metadata.get("kind") == "amendment":
        _record_amendment(raw_id, record, metadata)
        return
    program = extract_support_program(record)
    key = sha256(program.program_id.encode()).hexdigest()
    title = f"Гранты Москвы на оборудование и развитие · приказ № {program.order_number}"
    with engine.begin() as conn:
        previous = conn.exec_driver_sql(
            "SELECT program FROM sector_programs WHERE program_id=%s FOR UPDATE", (key,)
        ).scalar()
        if previous is None:
            conn.exec_driver_sql("""
                INSERT INTO sector_programs(program_id, raw_id, source_url, title, program, reason)
                VALUES (%s,%s,%s,%s,%s,(SELECT reason FROM sector_amendments WHERE program_id=%s
                       AND status='requires_review' ORDER BY raw_id DESC LIMIT 1))
            """, (key, raw_id, str(record.source_url), title, Jsonb(PROGRAM.dump_python(program, mode="json")), key))
        elif _terms(PROGRAM.validate_python(previous)) != _terms(program):
            conn.exec_driver_sql("""
                UPDATE sector_programs SET reason=%s WHERE program_id=%s
            """, ("Для одного приказа получены противоречивые условия. Требуется проверка редакции.", key))
        conn.exec_driver_sql("UPDATE raw_records SET processed_at=now() WHERE id=%s", (raw_id,))


def hold_source(source_url, reason):
    # A replaced document can withdraw an order or change its requirements.
    # Until it can be verified, its previous cohort must disappear.
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE sector_programs SET reason=%s WHERE source_url=%s AND reason IS NULL",
                             (reason, str(source_url)))


def _replace_matches(conn, key, program, at, registry_hash):
    conn.exec_driver_sql("DELETE FROM sector_matches WHERE program_id=%s", (key,))
    # The selection uses the main activity from the same registry row passed to ML.
    # Additional activities cannot qualify a company for this branch.
    query = text("""
        SELECT payload FROM companies
        WHERE (payload->>'main_okved') >= '10' AND (payload->>'main_okved') < '34'
    """).execution_options(yield_per=1000)
    count = 0
    product = _product()
    with conn.execute(query) as rows:
        for batch in rows.scalars().partitions(1000):
            matches = []
            for value in batch:
                company = Company.model_validate(value)
                assessment = assess_support_company(program, company, now=at)
                if assessment.status != "preliminary_match":
                    continue
                payload = dict(inn=company.inn, company_name=company.name, main_okved=company.main_okved,
                               region=company.region, registry_as_of=company.as_of.isoformat(), product=product,
                               registry_sha256=registry_hash, reason=assessment.reason,
                               checks=list(assessment.fields_to_verify))
                matches.append((key, company.inn, Jsonb(payload)))
            if matches:
                with conn.connection.driver_connection.cursor() as cursor:
                    cursor.executemany("INSERT INTO sector_matches VALUES (%s,%s,%s)", matches)
                count += len(matches)
    return count


def refresh_programs():
    at = current_time()
    with engine.begin() as conn:
        rows = conn.exec_driver_sql("SELECT * FROM sector_programs WHERE stage <> 'closed' FOR UPDATE").mappings().all()
        if not rows:
            return 0
        conn.execute(REGISTRY_WRITE_LOCK)
        registry_hash = conn.exec_driver_sql("SELECT report->>'sha256' FROM company_registry_snapshot").scalar()
        opened = 0
        for row in rows:
            program = PROGRAM.validate_python(row["program"])
            key = row["program_id"]
            reason = row["reason"]
            stage = "closed" if reason else program.stage_at(at)
            if stage == row["stage"] and (stage != "open" or registry_hash and row["snapshot_hash"] == registry_hash):
                continue
            had_matches = conn.exec_driver_sql(
                "SELECT EXISTS(SELECT FROM sector_matches WHERE program_id=%s)", (key,)
            ).scalar_one()
            count = 0
            if stage == "open":
                count = _replace_matches(conn, key, program, at, registry_hash)
            else:
                conn.exec_driver_sql("DELETE FROM sector_matches WHERE program_id=%s", (key,))
                reason = reason or "Срок общего приёма заявок завершён."
            revision = row["revision"]
            if bool(count) != had_matches:
                revision += 1
                kind = "sector_opened" if count else "sector_closed"
                notice_reason = reason or ("Подобраны компании по условиям программы." if count else
                                           "В актуальном снимке отсутствуют совпадающие компании.")
                notify(conn, key, revision, kind, dict(program_id=key, title=row["title"], reason=notice_reason,
                                                       matched_count=count, source_url=row["source_url"]))
                opened += int(bool(count))
            conn.exec_driver_sql("""
                UPDATE sector_programs SET stage=%s, revision=%s, snapshot_hash=%s, reason=%s WHERE program_id=%s
            """, (stage, revision, registry_hash, reason, key))
        return opened


def _effective_stage(row, at):
    return "closed" if row["reason"] else PROGRAM.validate_python(row["program"]).stage_at(at)


def list_programs():
    at = current_time()
    product = _product()
    with engine.connect() as conn:
        rows = conn.exec_driver_sql("""
            SELECT s.*, r.source AS source_name,
                   (SELECT jsonb_agg(jsonb_build_object('source_url',doc.payload->>'source_url',
                           'title',doc.payload#>>'{metadata,support_program,title}','status',a.status,
                           'reason',a.reason) ORDER BY a.raw_id)
                    FROM sector_amendments a JOIN raw_records doc ON doc.id=a.raw_id
                    WHERE a.program_id=s.program_id) AS amendments,
                   (SELECT count(*) FROM sector_matches m WHERE m.program_id=s.program_id) AS matched_count
            FROM sector_programs s JOIN raw_records r ON r.id=s.raw_id ORDER BY s.raw_id DESC
        """).mappings()
        result = []
        for row in rows:
            stage = _effective_stage(row, at)
            details = row["program"]
            result.append(dict(program_id=row["program_id"], title=row["title"], source_name=row["source_name"],
                               source_url=row["source_url"], opens_at=details["opens_at"], closes_at=details["closes_at"],
                               stage=stage, reason=row["reason"], product=product, evidence=details["evidence"],
                               amendments=row["amendments"] or [],
                               matched_count=row["matched_count"] if stage == "open" else 0))
        return result


def list_matches(program_id, limit, offset, *, inn=None):
    with engine.connect() as conn:
        row = conn.exec_driver_sql("SELECT * FROM sector_programs WHERE program_id=%s", (program_id,)).mappings().first()
        if row is None:
            return None
        if _effective_stage(row, current_time()) != "open":
            return []
        query = "SELECT payload FROM sector_matches WHERE program_id=%s"
        params = [program_id]
        if inn is not None:
            query += " AND inn=%s"
            params.append(inn)
        matches = conn.exec_driver_sql(query + " ORDER BY inn LIMIT %s OFFSET %s",
                                       (*params, limit, offset)).scalars().all()
        risk = enrich_events(conn, [{**match, "triggers": [{"type": "product", "credit": True}]} for match in matches])
        return [{**match, "product": _product(), "risk_review": event["risk_review"],
                 "credit_blocked": event["triggers"][0].get("blocked", False)}
                for match, event in zip(matches, risk)]
