from collections.abc import AsyncIterator
from typing import Annotated
from urllib.parse import unquote

from fastapi import Depends, HTTPException, Request
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from backend.app.config import Settings


def get_database_url(settings: Settings) -> URL:
    """Validate and normalize the PostgreSQL URL used by the app and Alembic."""
    secret = settings.database_url
    if secret is None:
        raise ValueError("Set SERVICEWATCH_DATABASE_URL to create a database engine.")

    raw_url = secret.get_secret_value()
    scheme, _, location = raw_url.partition("://")
    scheme = scheme.lower()
    if scheme == "postgresql+asyncpg":
        raise ValueError("The asyncpg driver is not supported. Use postgresql+psycopg.")
    if scheme not in {"postgresql", "postgresql+psycopg"}:
        raise ValueError("SERVICEWATCH_DATABASE_URL must use PostgreSQL with psycopg.")

    authority = location.split("/", 1)[0].rsplit("@", 1)[-1]
    if "," in authority:
        raise ValueError("Multiple hosts in the database URL authority are not supported.")

    try:
        # SQLAlchemy substitutes invalid UTF-8 by default. Reject it before parsing.
        unquote(raw_url, errors="strict")
        url = make_url(raw_url, keep_blank_values=True)
        # Engine plugins may run code during construction and consume URL options.
        if url.host and url.database and {"plugin", "plugins"}.isdisjoint(url.query):
            return url.set(drivername="postgresql+psycopg", host=unquote(url.host))
    except (SQLAlchemyError, ValueError, TypeError):
        pass

    # Raise outside the handler so the underlying exception is not chained.
    raise ValueError("SERVICEWATCH_DATABASE_URL has an unsupported structure for the psycopg engine.")


def create_database_engine(settings: Settings) -> AsyncEngine:
    """Build a lazy psycopg engine that the caller is responsible for disposing."""
    url = get_database_url(settings)
    try:
        return create_async_engine(url, hide_parameters=True)
    except (SQLAlchemyError, ValueError, TypeError):
        pass
    raise ValueError("SERVICEWATCH_DATABASE_URL has an unsupported structure for the psycopg engine.")


async def dispose_database_engine(engine: AsyncEngine) -> None:
    """Dispose the engine without surfacing raw driver errors at shutdown."""
    try:
        await engine.dispose()
    except SQLAlchemyError:
        pass
    else:
        return
    raise RuntimeError("Database engine disposal failed.")


async def get_database_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Close one session per request. Callers own transaction commits and rollbacks."""
    factory: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "database_session_factory", None
    )
    if factory is None:
        raise HTTPException(status_code=503, detail="Database is not configured.")

    try:
        async with factory() as session:
            yield session
    except SQLAlchemyError:
        pass
    else:
        return
    raise HTTPException(status_code=503, detail="Database operation failed.")


DatabaseSession = Annotated[AsyncSession, Depends(get_database_session, scope="function")]
