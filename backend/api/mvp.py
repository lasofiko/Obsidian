from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import text

from backend.models.event import Event
from backend.processing import process_queue
from backend.repositories.registry import engine, get_company_by_inn
from shared.contracts import Company, Trigger

router = APIRouter()


@router.get("/health")
def health():
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return {"status": "ok"}


@router.get("/api/companies/{inn}", response_model=Company)
def company(inn: str):
    value = get_company_by_inn(inn)
    if value is None:
        raise HTTPException(404, "ИНН отсутствует в реестре")
    return value


@router.get("/api/events", response_model=list[Event])
def events(inn: str | None = None, event_type: str | None = None,
           limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    with engine.connect() as conn:
        return conn.execute(text("""
            SELECT payload FROM events WHERE payload->>'inn'=coalesce(:inn,payload->>'inn')
            AND payload->>'event_type'=coalesce(:kind,payload->>'event_type')
            ORDER BY created_at DESC,event_id LIMIT :limit OFFSET :offset
        """), dict(inn=inn, kind=event_type, limit=limit, offset=offset)).scalars().all()


@router.get("/api/events/{event_id}", response_model=Event)
def event(event_id: str):
    with engine.connect() as conn:
        value = conn.scalar(text("SELECT payload FROM events WHERE event_id=:id"), {"id": event_id})
        if value is None:
            raise HTTPException(404, "Событие отсутствует в ленте")
        sources = conn.execute(text("""
            SELECT r.payload FROM event_sources s JOIN raw_records r ON r.id=s.raw_record_id
            WHERE s.event_id=:id ORDER BY r.id
        """), {"id": event_id}).scalars()
        for record in sources:
            source = {"name": record["source"], "url": record["source_url"]}
            if source not in value["sources"]:
                value["sources"].append(source)
        return value


@router.get("/api/triggers", response_model=list[Trigger])
def triggers(inn: str | None = None, limit: int = Query(50, ge=1, le=200),
             offset: int = Query(0, ge=0)):
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT t.event_id,e.payload->>'inn',t.payload,t.formed_at FROM triggers t JOIN events e USING(event_id)
            WHERE e.payload->>'inn'=coalesce(:inn,e.payload->>'inn')
            ORDER BY e.created_at DESC,t.event_id,t.rule_id LIMIT :limit OFFSET :offset
        """), dict(inn=inn, limit=limit, offset=offset))
        return [Trigger(event_id=key, inn=company_inn,
                        type="sale" if payload["type"] == "product" else "risk",
                        product_or_risk=payload["product"] or payload["reason"],
                        rule_id=payload["rule_id"], reason=payload["reason"], formed_at=at)
                for key, company_inn, payload, at in rows]


@router.get("/api/stats")
def stats():
    with engine.connect() as conn:
        return dict(conn.execute(text("""
            SELECT (SELECT count(*) FROM companies) AS companies,
                   (SELECT count(*) FROM events) AS events,
                   (SELECT count(*) FROM triggers) AS triggers,
                   (SELECT count(*) FROM raw_records WHERE processed_at IS NULL) AS pending
        """)).mappings().one())


@router.get("/api/pipeline/status")
def status():
    with engine.connect() as conn:
        row = conn.execute(text("SELECT * FROM pipeline_runs ORDER BY id DESC LIMIT 1")).mappings().first()
        return dict(row) if row else None


@router.post("/api/pipeline/run")
def run():
    return process_queue()
