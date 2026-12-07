from contextlib import asynccontextmanager
from secrets import compare_digest

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError

from backend.api.admin_reviews import router as admin_router
from backend.api.assistant import router as assistant_router
from backend.api.mvp import router as mvp_router
from backend.api.recommendations import router as recommendation_router
from backend.api.routes import router
from backend.runtime import SERVICE_KEY_HEADER, api_settings, require_control_database

async def database_unavailable(request, exc):
    return JSONResponse(status_code=503, content={"detail": "База данных недоступна"})


def validate_demo_database():
    from backend.repositories.registry import engine

    with engine.connect() as conn:
        require_control_database(conn)


def create_app():
    mode, key = api_settings()
    production = mode == "production"
    @asynccontextmanager
    async def lifespan(app):
        if mode == "demo":
            validate_demo_database()
        yield

    app = FastAPI(title="FactScope — движок событий ПСБ", openapi_url=None if production else "/openapi.json",
                  lifespan=lifespan)
    app.state.mode = mode
    app.include_router(router)
    app.include_router(mvp_router)
    app.include_router(recommendation_router)
    app.include_router(assistant_router)
    app.include_router(admin_router)
    app.add_exception_handler(OperationalError, database_unavailable)

    if production:
        expected_key = key.encode("ascii")

        @app.middleware("http")
        async def authenticate_service(request, call_next):
            if request.url.path == "/health" and request.method == "GET":
                return await call_next(request)
            values = request.headers.getlist(SERVICE_KEY_HEADER)
            if len(values) != 1 or not compare_digest(values[0].encode("utf-8"), expected_key):
                return JSONResponse(status_code=401, content={"detail": "Требуется ключ сервиса"},
                                    headers={"Cache-Control": "no-store"})
            response = await call_next(request)
            response.headers["Cache-Control"] = "private, no-store"
            return response

    return app


app = create_app()
