from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import text

from backend.api.admin_reviews import require_operational_admin
from backend.api.recommendations import optional_manager, require_manager
from backend.models.event import Event, SelectionEvent
from backend.pipeline_monitor import latest_run, public_data_status, queue_status, readiness, source_status
from backend.processing import process_queue
from backend.repositories.registry import engine, get_company_by_inn
from backend.repositories.selection import select_events, filter_options
from backend.repositories.demo_observations import select_observations, observation_options
from backend.repositories.sector import list_matches, list_programs
from backend.repositories.risk_context import enrich_events
from backend.rules import load_catalog
from backend.runtime import DEMO_DATABASE
from collectors.company_contacts import collect_contacts
from shared.company_contacts import CompanyContacts
from shared.contracts import Company, Inn, Trigger
from datetime import date

router = APIRouter()


@router.get("/api/trigger-catalog")
def trigger_catalog():
    catalog = load_catalog()
    return catalog.model_dump(mode="json")


@router.get("/api/sector-programs")
def sector_programs():
    return list_programs()


@router.get("/api/sector-programs/{program_id}/companies")
def sector_companies(program_id: str, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                     inn: str | None = Query(None, pattern=r"^(?:[0-9]{10}|[0-9]{12})$")):
    matches = list_matches(program_id, limit, offset, inn=inn)
    if matches is None:
        raise HTTPException(404, "Отбор отсутствует в отраслевом радаре")
    return matches


def _demo_materials(request: Request):
    if request.app.state.mode != "demo":
        raise HTTPException(404, "Демонстрационный раздел недоступен")
    with engine.connect() as conn:
        if conn.scalar(text("SELECT current_database()")) != DEMO_DATABASE:
            raise HTTPException(404, "Демонстрационный раздел недоступен")
        return [dict(row) for row in conn.execute(text(
            "SELECT kind,document_id,payload FROM demo_materials ORDER BY kind,document_id"
        )).mappings()]


@router.get("/api/demo/materials")
def demo_materials(request: Request):
    return _demo_materials(request)


@router.get("/api/demo/observations/filters")
def demo_observation_filters(request: Request):
    return observation_options(_demo_materials(request))


@router.get("/api/demo/observations")
def demo_observations(request: Request, search: str | None = Query(None, max_length=200), event_type: str | None = None,
                      region: str | None = None, category: str | None = None, okved: str | None = None,
                      rule_id: str | None = None, product: str | None = None,
                      date_from: date | None = None, date_to: date | None = None):
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "Начало периода позже окончания")
    return select_observations(_demo_materials(request), search=search, event_type=event_type, region=region,
                               category=category, okved=okved, rule_id=rule_id, product=product,
                               date_from=date_from, date_to=date_to)


@router.get("/api/selection/filters")
def selection_filters():
    return filter_options()


@router.get("/api/selection", response_model=list[SelectionEvent])
def selection(search: str | None = Query(None, max_length=200), event_type: str | None = None,
              region: str | None = None, category: str | None = None, okved: str | None = None,
              rule_id: str | None = None, product: str | None = None,
              date_from: date | None = None, date_to: date | None = None,
              priority: str | None = None, signal_type: str | None = None,
              trigger_category: str | None = None, source: str | None = None, has_risk: bool | None = None):
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "Начало периода позже окончания")
    return select_events(search.strip() or None if search else None, event_type, region, category,
                         okved, rule_id, product, date_from, date_to,
                         priority, signal_type, trigger_category, source, has_risk)


@router.get("/api/companies", response_model=list[Company])
def companies(search: str | None = Query(None, max_length=200), region: str | None = None,
              limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
              after_inn: Inn | None = None):
    conditions = []
    params = {"limit": limit, "offset": offset}
    if search and (term := search.strip()):
        escaped = term.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        params["pattern"] = f"%{escaped}%"
        conditions.append("(lower(payload->>'name') LIKE lower(:pattern) ESCAPE '!' OR inn LIKE :pattern ESCAPE '!')")
    if region is not None:
        params["region"] = region
        conditions.append("region = :region")
    if after_inn is not None:
        params["after_inn"] = after_inn
        conditions.append("inn > :after_inn")
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with engine.connect() as conn:
        if "pattern" in params:
            # A generic plan cannot estimate a substring's selectivity and can scan the registry.
            conn.exec_driver_sql("SET LOCAL plan_cache_mode = force_custom_plan")
        return conn.execute(text(
            "SELECT payload FROM companies" + where + " ORDER BY inn LIMIT :limit OFFSET :offset"
        ), params).scalars().all()


@router.get("/health")
def health():
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return {"status": "ok"}


@router.get("/ready")
def ready():
    with engine.connect() as conn:
        failures = readiness(conn)
    if failures:
        raise HTTPException(503, {"status": "degraded", "checks": failures})
    return {"status": "ok"}


@router.get("/api/companies/{inn}", response_model=Company)
def company(inn: str):
    value = get_company_by_inn(inn)
    if value is None:
        raise HTTPException(404, "ИНН отсутствует в реестре")
    return value


@router.get("/api/companies/{inn}/contacts", response_model=CompanyContacts)
def company_contacts(inn: Inn, request: Request, website: str | None = Query(None, min_length=1, max_length=2048),
                     manager=Depends(optional_manager)):
    if request.app.state.mode == "production":
        require_manager(manager)
    record = company(inn)
    try:
        return collect_contacts(inn, ogrn=record.ogrn, website=website)
    except ValueError as exc:
        raise HTTPException(422, "Укажите публичный HTTPS-сайт компании без параметров запроса") from exc
    except OSError as exc:
        raise HTTPException(503, "Источник контактов недоступен. Повторите поиск позже.") from exc


@router.get("/api/events", response_model=list[Event])
def events(inn: str | None = None, event_type: str | None = None,
           limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT payload FROM visible_events WHERE payload->>'inn'=coalesce(:inn,payload->>'inn')
            AND payload->>'event_type'=coalesce(:kind,payload->>'event_type')
            ORDER BY created_at DESC,event_id LIMIT :limit OFFSET :offset
        """), dict(inn=inn, kind=event_type, limit=limit, offset=offset)).scalars().all()
        return enrich_events(conn, rows)


@router.get("/api/events/{event_id}", response_model=SelectionEvent)
def event(event_id: str):
    if selected := select_events(event_id=event_id):
        return selected[0]
    raise HTTPException(404, "Событие отсутствует в ленте")


@router.get("/api/triggers", response_model=list[Trigger])
def triggers(inn: str | None = None, limit: int = Query(50, ge=1, le=200),
             offset: int = Query(0, ge=0)):
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT t.event_id,e.payload->>'inn',t.payload,t.formed_at,e.payload FROM triggers t JOIN visible_events e USING(event_id)
            WHERE e.payload->>'inn'=coalesce(:inn,e.payload->>'inn')
            ORDER BY e.created_at DESC,t.event_id,t.rule_id LIMIT :limit OFFSET :offset
        """), dict(inn=inn, limit=limit, offset=offset)).all()
        enriched = enrich_events(conn, list({key: event for key, _, _, _, event in rows}.values()))
        current = {(event["event_id"], trigger["rule_id"]): trigger
                   for event in enriched for trigger in event["triggers"]}
        return [Trigger(event_id=key, inn=company_inn,
                        type="sale" if payload["type"] == "product" else "risk",
                        product_or_risk=payload["product"] or payload["reason"],
                        rule_id=payload["rule_id"], reason=payload["reason"], formed_at=at,
                        **{field: value for field, value in current.get((key, payload["rule_id"]), {}).items()
                           if field in {"situation", "category", "priority", "matched_rule_ids", "additional", "checks", "blocked"}})
                for key, company_inn, payload, at, _ in rows]


@router.get("/api/stats")
def stats():
    with engine.connect() as conn:
        return dict(conn.execute(text("""
            SELECT registered_company_count() AS companies,
                   (SELECT count(*) FROM events) AS events,
                   (SELECT count(*) FROM visible_events) AS visible_events,
                   (SELECT count(*) FROM triggers) AS triggers,
                   (SELECT count(*) FROM raw_records WHERE processed_at IS NULL AND dead_lettered_at IS NULL) AS pending
        """)).mappings().one())


@router.get("/api/data-status")
def data_status():
    with engine.connect() as conn:
        return public_data_status(conn)


@router.get("/api/pipeline/status")
def status():
    with engine.connect() as conn:
        run = latest_run(conn)
        if run is None:
            return None
        return {**run, "queue": queue_status(conn), "sources": source_status(conn)}


@router.post("/api/pipeline/run", dependencies=[Depends(require_operational_admin)])
def run():
    return process_queue()
