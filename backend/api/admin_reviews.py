"""Administrator-only moderation endpoints."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints

from backend.api.recommendations import optional_manager, require_manager
from backend.repositories import admin_reviews

router = APIRouter(prefix="/api/admin", tags=["admin"])
Reference = Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")]
Comment = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class CandidateReview(BaseModel):
    request_id: UUID
    processed_at: AwareDatetime
    action: Literal["approve", "reject", "hold"]
    comment: Comment


class SignalReview(BaseModel):
    request_id: UUID
    revision: int = Field(ge=1)
    action: Literal["withdraw", "keep", "hold"]
    comment: Comment


def require_admin(response: Response, manager=Depends(require_manager)):
    if not manager["can_moderate"]:
        raise HTTPException(403, "Этот ключ не даёт доступа к кабинету администратора.")
    response.headers["Cache-Control"] = "private, no-store"
    return manager


def require_operational_admin(request: Request, response: Response, manager=Depends(optional_manager)):
    if request.app.state.mode != "local":
        require_admin(response, require_manager(manager))


@router.get("/session")
def session(actor=Depends(require_admin)):
    return {"name": actor["name"]}


@router.get("/quality")
def quality(actor=Depends(require_admin)):
    return admin_reviews.quality_summary()


@router.get("/reviews/{view}")
def reviews(view: Literal["queue", "signals", "journal"],
            limit: Annotated[int, Query(ge=1, le=50)] = 20,
            offset: Annotated[int, Query(ge=0)] = 0, actor=Depends(require_admin)):
    return admin_reviews.list_reviews(view, limit, offset)


def _record(kind, reference, value, actor):
    try:
        return {"outcome": admin_reviews.record_review(kind, reference, value, actor)}
    except admin_reviews.ReviewChanged as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/candidates/{reference}/review")
def review_candidate(reference: Reference, value: CandidateReview, actor=Depends(require_admin)):
    return _record("candidate", reference, value, actor)


@router.post("/signals/{reference}/review")
def review_signal(reference: Reference, value: SignalReview, actor=Depends(require_admin)):
    return _record("signal", reference, value, actor)
