import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.app.api.monitors import router as monitoring_router
from backend.app.config import Settings
from backend.app.database import create_database_engine, dispose_database_engine
from backend.app.logging_config import application_logging
from backend.app.services.worker import MonitoringWorker


def create_server_loop() -> asyncio.AbstractEventLoop:
    """Create the event loop for Uvicorn without modifying asyncio's global policy."""
    if sys.platform == "win32":
        return asyncio.SelectorEventLoop()
    return asyncio.new_event_loop()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    if hasattr(app.state, "settings"):
        raise RuntimeError("Application lifespan already active.")
    settings = Settings()
    with application_logging(settings.log_level) as logger:
        engine = None
        worker = None
        app.state.settings = settings
        app.state.database_session_factory = None
        try:
            if settings.database_url is not None:
                engine = create_database_engine(settings)
                app.state.database_session_factory = async_sessionmaker(engine, expire_on_commit=False)
            if settings.monitoring_enabled:
                if engine is None:
                    raise ValueError("Monitoring requires a configured database.")
                worker = MonitoringWorker(app.state.database_session_factory, settings.monitoring_poll_seconds)
                await worker.start()
            logger.info("Application started (env=%s)", settings.env)
            yield
        finally:
            try:
                if worker is not None:
                    await worker.aclose()
            finally:
                try:
                    if worker is not None and not worker.released:
                        # Keep ownership and reject replacement after an incomplete drain.
                        app.state.incomplete_worker = worker
                        logger.error("Monitoring resources still owned. Restart process safely.")
                    elif engine is not None:
                        await dispose_database_engine(engine)
                finally:
                    if worker is None or worker.released:
                        del app.state.database_session_factory
                        del app.state.settings
                        logger.info("Application stopped")


app = FastAPI(title="ServiceWatch", lifespan=lifespan)
app.include_router(monitoring_router)


@app.get("/health/live")
async def health_live() -> dict[str, str]:
    return {"status": "ok"}
