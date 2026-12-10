import asyncio

from alembic import context
from alembic.util import CommandError
from pydantic import ValidationError
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from backend.app.config import Settings
from backend.app.database import create_database_engine, dispose_database_engine, get_database_url
from backend.app.main import create_server_loop
from backend.app.models import Base


def run_migrations_offline(settings: Settings) -> None:
    url = get_database_url(settings)
    # Offline SQL needs the dialect only. Keep credentials out of Alembic's configuration.
    context.configure(dialect_name=url.drivername, target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def migrate_connection(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online(settings: Settings) -> None:
    engine = create_database_engine(settings)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrate_connection)
    finally:
        await dispose_database_engine(engine)


def run_migrations() -> None:
    try:
        settings = Settings()
        if settings.database_url is None:
            raise CommandError("Set SERVICEWATCH_DATABASE_URL before running migrations.")
        if context.is_offline_mode():
            run_migrations_offline(settings)
        else:
            asyncio.run(run_migrations_online(settings), loop_factory=create_server_loop)
    except ValidationError:
        message = "Invalid ServiceWatch settings. Check SERVICEWATCH_DATABASE_URL."
    except ValueError:
        message = "Invalid or unsupported SERVICEWATCH_DATABASE_URL. Use PostgreSQL with psycopg."
    except (SQLAlchemyError, OSError, RuntimeError):
        message = "Database migration failed. Check connectivity, credentials, and migration state."
    else:
        return
    # Do not attach a driver traceback, which may contain connection details.
    raise CommandError(message)


run_migrations()
