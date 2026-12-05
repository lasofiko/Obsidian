from sqlalchemy.exc import OperationalError
from fastapi import APIRouter, HTTPException, Query

from backend.database.events import list_candidates, list_events, list_notifications
from backend.models.event import Event

router = APIRouter()


@router.get("/status")
def status():
    return {"status": "ok"}


@router.get("/events", response_model=list[Event])
def events():
    try:
        return list_events()
    except OperationalError as exc:
        raise HTTPException(503, "База событий недоступна") from exc


@router.get("/candidates")
def candidates():
    try:
        return list_candidates()
    except OperationalError as exc:
        raise HTTPException(503, "База событий недоступна") from exc


@router.get("/notifications")
def notifications(after: int = Query(0, ge=0)):
    try:
        return list_notifications(after)
    except OperationalError as exc:
        raise HTTPException(503, "База событий недоступна") from exc
