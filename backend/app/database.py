from urllib.parse import unquote

from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from backend.app.config import Settings


def create_database_engine(settings: Settings) -> AsyncEngine:
    """Build a lazy psycopg engine that the caller is responsible for disposing."""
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
            url = url.set(drivername="postgresql+psycopg", host=unquote(url.host))
            return create_async_engine(url)
    except (SQLAlchemyError, ValueError, TypeError):
        pass

    # Raise outside the handler so the underlying exception is not chained.
    raise ValueError("SERVICEWATCH_DATABASE_URL has an unsupported structure for the psycopg engine.")
