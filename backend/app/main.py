from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from backend.app.config import Settings
from backend.app.logging_config import application_logging


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = Settings()
    with application_logging(settings.log_level) as logger:
        app.state.settings = settings
        try:
            logger.info("Application started (env=%s)", settings.env)
            yield
        finally:
            del app.state.settings
            logger.info("Application stopped")


app = FastAPI(title="ServiceWatch", lifespan=lifespan)


@app.get("/health/live")
async def health_live() -> dict[str, str]:
    return {"status": "ok"}
