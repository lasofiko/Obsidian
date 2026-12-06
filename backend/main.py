from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError

from backend.api.admin_reviews import router as admin_router
from backend.api.assistant import router as assistant_router
from backend.api.mvp import router as mvp_router
from backend.api.recommendations import router as recommendation_router
from backend.api.routes import router

app = FastAPI(title="FactScope — движок событий ПСБ")
app.include_router(router)
app.include_router(mvp_router)
app.include_router(recommendation_router)
app.include_router(assistant_router)
app.include_router(admin_router)


@app.exception_handler(OperationalError)
async def database_unavailable(request, exc):
    return JSONResponse(status_code=503, content={"detail": "База данных недоступна"})
