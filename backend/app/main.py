import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ipaddress import ip_address

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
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
            app.state.monitoring_worker = worker
            try:
                yield
            finally:
                del app.state.monitoring_worker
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


_PROBE_SECONDS = 2.0


@app.get("/health/ready", responses={503: {"description": "Not ready"}})
async def health_ready(request: Request) -> JSONResponse:
    state = request.app.state
    unavailable = JSONResponse({"status": "unavailable"}, status_code=503)
    try:
        settings = state.settings
        worker = state.monitoring_worker
        factory = state.database_session_factory
        if factory is None or (settings.monitoring_enabled and not worker.running):
            return unavailable

        # Do not trigger a hostname lookup on a cold pool checkout.
        url = factory.kw["bind"].url
        ip_address(url.query.get("hostaddr", url.query.get("host", url.host)))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _PROBE_SECONDS
        async with factory() as session:
            async with asyncio.timeout_at(deadline):
                result = await session.scalar(text("SELECT 1"))
        if (result != 1 or loop.time() >= deadline or state.settings is not settings
                or state.database_session_factory is not factory or state.monitoring_worker is not worker
                or (settings.monitoring_enabled and not worker.running)):
            return unavailable
    except Exception:
        # Never return driver diagnostics. External cancellation remains a BaseException.
        return unavailable
    return JSONResponse({"status": "ready"})
