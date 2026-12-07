"""Recommendation feed, guided selections and private manager profile."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend import recommendation_managers as managers
from backend.models.recommendation import (EventId, FeedPage, Impressions, Interaction, ManagerPreferences,
                                           RecommendationDetail, RecommendationFilters)
from backend.repositories import recommendations

router = APIRouter(prefix="/api", tags=["recommendations"])
bearer = HTTPBearer(auto_error=False)


def unauthorized():
    return HTTPException(401, "Для доступа нужен действующий ключ менеджера", headers={"WWW-Authenticate": "Bearer"})


def optional_manager(request: Request, response: Response,
                     credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    if "Authorization" not in request.headers:
        return None
    if not credentials or (manager := managers.find_manager(credentials.credentials)) is None:
        raise unauthorized()
    response.headers["Cache-Control"] = "private, no-store"
    return manager


def require_manager(manager=Depends(optional_manager)):
    if manager is None:
        raise unauthorized()
    return manager


@router.get("/recommendations", response_model=FeedPage)
def list_companies(filters: Annotated[RecommendationFilters, Query()], manager=Depends(optional_manager)):
    if filters.view in ("favorite", "working", "new", "review") and manager is None:
        raise unauthorized()
    if filters.view == "review" and not manager["can_moderate"]:
        raise HTTPException(403, "Требуются права администратора")
    try:
        return recommendations.list_recommendations(filters, manager)
    except recommendations.StaleCursor as exc:
        raise HTTPException(409, "Подборка изменилась. Откройте первую страницу.") from exc
    except ValueError as exc:
        if filters.cursor and str(exc) == "Недействительный курсор рекомендаций":
            raise HTTPException(422, str(exc)) from exc
        raise


@router.get("/recommendations/filters")
def filter_options():
    return recommendations.filter_options()


@router.get("/triggers/featured")
def featured_triggers(manager=Depends(optional_manager)):
    return recommendations.featured_triggers(manager)


@router.post("/recommendations/impressions", status_code=204)
def impressions(value: Impressions, manager=Depends(require_manager)):
    managers.record_impressions(manager, value.ids)


@router.get("/recommendations/{event_id}", response_model=RecommendationDetail)
def recommendation(event_id: EventId, limit: Annotated[int, Query(ge=1, le=50)] = 20,
                   offset: Annotated[int, Query(ge=0, le=10000)] = 0):
    details = recommendations.recommendation_detail(event_id, limit, offset)
    if details is None:
        raise HTTPException(404, "Рекомендация больше недоступна. Обновите ленту.")
    return details


@router.put("/recommendations/{event_id}/interaction", status_code=204)
def set_interaction(event_id: EventId, value: Interaction, manager=Depends(require_manager)):
    if not managers.set_interaction(manager, event_id, value):
        raise HTTPException(404, "Рекомендация больше недоступна. Обновите ленту.")


@router.post("/recommendation-manager/login")
def login(manager=Depends(require_manager)):
    result = managers.mark_login(manager)
    if result is None:
        raise unauthorized()
    return dict(result)


@router.get("/recommendation-manager/preferences", response_model=ManagerPreferences)
def get_preferences(manager=Depends(require_manager)):
    return manager["preferences"]


@router.put("/recommendation-manager/preferences", response_model=ManagerPreferences)
def update_preferences(value: ManagerPreferences, manager=Depends(require_manager)):
    managers.save_preferences(manager, value)
    return value
