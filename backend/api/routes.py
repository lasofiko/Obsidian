import psycopg
from fastapi import APIRouter, HTTPException

from backend.database.events import list_events
from backend.models.event import Event

router = APIRouter()


@router.get("/status")
def status():
    return {"status": "ok"}


@router.get("/events", response_model=list[Event])
def events():
    try:
        return list_events()
    except psycopg.OperationalError as exc:
        raise HTTPException(503, "База событий недоступна") from exc
