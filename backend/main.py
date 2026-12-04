from fastapi import FastAPI

from backend.api.routes import router

app = FastAPI(title="Obsidian — движок событий ПСБ")
app.include_router(router)
