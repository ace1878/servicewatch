import asyncio
import os
import secrets
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import SplitResult, unquote, urlsplit

import pytest
from fastapi import Request
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from backend.app.config import Settings
from backend.app.database import create_database_engine, get_database_session
from backend.app.main import app, create_server_loop, lifespan


@pytest.fixture
def local_database_url() -> SplitResult:
    raw_url = os.environ.get("SERVICEWATCH_TEST_DATABASE_URL")
    if not raw_url:
        pytest.skip("Set SERVICEWATCH_TEST_DATABASE_URL for the local PostgreSQL integration tests.")
    try:
        url = urlsplit(raw_url)
    except ValueError:
        pytest.fail("Invalid PostgreSQL test URL.", pytrace=False)
    if (
        url.scheme not in {"postgresql", "postgresql+psycopg"}
        or url.netloc.rpartition("@")[2] != "127.0.0.1:15432"
        or url.username != "servicewatch_test"
        or not url.password
        or url.path != "/servicewatch_test"
        or url.query
        or url.fragment
    ):
        pytest.fail("Use the designated local test database and a URL without options.", pytrace=False)
    return url


@asynccontextmanager
async def managed_engine(url: SplitResult) -> AsyncIterator[AsyncEngine]:
    # Pin the address as well as the host so libpq defaults cannot redirect the connection.
    dsn = url._replace(query="hostaddr=127.0.0.1&connect_timeout=5").geturl()
    engine = create_database_engine(Settings(database_url=dsn, _env_file=None))
    pool = engine.pool
    try:
        yield engine
    finally:
        async with asyncio.timeout(8):
            await engine.dispose()
        if engine.pool is pool or pool.checkedout() != 0:
            pytest.fail("The engine pool was not disposed cleanly.", pytrace=False)


def run_integration(check: Coroutine[None, None, None]) -> None:
    try:
        asyncio.run(check, loop_factory=create_server_loop)
    except Exception as error:
        error_type = type(error).__name__
    else:
        return
    # Driver errors can contain connection data. Keep the original error out of the output.
    pytest.fail(f"PostgreSQL integration raised {error_type}.", pytrace=False)


def test_postgresql_select_one_and_close(local_database_url: SplitResult) -> None:
    async def check() -> None:
        async with managed_engine(local_database_url) as engine:
            async with asyncio.timeout(10):
                async with engine.connect() as connection:
                    result = await connection.scalar(text("SELECT 1"))
                    server_version = await connection.scalar(text("SHOW server_version"))
            if not connection.closed:
                pytest.fail("The connection did not close after SELECT 1.", pytrace=False)
            if type(result) is not int or result != 1:
                pytest.fail("SELECT 1 did not return integer 1.", pytrace=False)
        print(
            f"SELECT 1 returned integer 1 on PostgreSQL {server_version} "
            f"using {type(asyncio.get_running_loop()).__name__}; connection and pool closed."
        )

    run_integration(check())


def test_postgresql_auth_failure_disposes_engine(local_database_url: SplitResult) -> None:
    password = secrets.token_urlsafe(32)
    invalid_url = local_database_url._replace(
        netloc=f"servicewatch_test:{password}@127.0.0.1:15432"
    )

    async def check() -> None:
        async with managed_engine(invalid_url) as engine:
            try:
                async with asyncio.timeout(10):
                    async with engine.connect():
                        pytest.fail("PostgreSQL accepted an invalid test password.", pytrace=False)
            except OperationalError as error:
                if "password authentication failed" not in str(error.orig):
                    pytest.fail("The connection failed for a reason other than authentication.", pytrace=False)
        print("PostgreSQL rejected the invalid password; the engine pool was disposed.")

    run_integration(check())


def test_request_sessions_with_postgresql(
    local_database_url: SplitResult, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dsn = local_database_url._replace(query="hostaddr=127.0.0.1&connect_timeout=5").geturl()
    monkeypatch.setenv("SERVICEWATCH_DATABASE_URL", dsn)

    async def check() -> None:
        request = Request({"type": "http", "app": app})
        session_scope = asynccontextmanager(get_database_session)
        events: list[str] = []
        async with lifespan(app):
            engine = app.state.database_session_factory.kw["bind"]
            pool = engine.pool
            event.listen(engine.sync_engine, "commit", lambda connection: events.append("commit"))
            event.listen(engine.sync_engine, "rollback", lambda connection: events.append("rollback"))
            async with asyncio.timeout(12):
                async with session_scope(request) as first, session_scope(request) as second:
                    assert first is not second
                    async with first.begin():
                        assert await first.scalar(text("SELECT 1")) == 1
                        assert not second.in_transaction()
                    assert events == ["commit"]
                    assert await second.scalar(text("SELECT 1")) == 1
                assert events == ["commit", "rollback"]
                with pytest.raises(RuntimeError, match="Abort request"):
                    async with session_scope(request) as failed:
                        assert await failed.scalar(text("SELECT 1")) == 1
                        raise RuntimeError("Abort request")
                assert events == ["commit", "rollback", "rollback"]
                assert pool.checkedout() == 0
            assert not first.in_transaction() and not second.in_transaction()
        assert engine.pool is not pool
        assert not hasattr(app.state, "database_session_factory")

    run_integration(check())


def test_alembic_migrates_temporary_database(local_database_url: SplitResult, tmp_path: Path) -> None:
    name = "servicewatch_migration_" + uuid.uuid4().hex
    config = Path(__file__).resolve().parents[1] / "alembic.ini"
    temporary_url = local_database_url._replace(path="/" + name)
    dsn = temporary_url._replace(query="hostaddr=127.0.0.1&connect_timeout=5").geturl()
    wrong_password = secrets.token_urlsafe(32)
    wrong_dsn = temporary_url._replace(
        netloc=f"servicewatch_test:{wrong_password}@127.0.0.1:15432",
        query="hostaddr=127.0.0.1&connect_timeout=5",
    ).geturl()
    password = unquote(local_database_url.password or "")

    async def cli(*args: str, url: str | None = dsn, error: str | None = None) -> str:
        env = os.environ.copy()
        env.pop("SERVICEWATCH_DATABASE_URL", None)
        if url is not None:
            env["SERVICEWATCH_DATABASE_URL"] = url
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-W", "error", "-m", "alembic", "-c", str(config), *args],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15,
        )
        output = result.stdout + result.stderr
        if any(secret in output for secret in (password, wrong_password, dsn, wrong_dsn)):
            pytest.fail("Alembic output exposed test credentials.", pytrace=False)
        print(f"$ alembic {' '.join(args)} [exit {result.returncode}]\n{output.rstrip()}")
        if error:
            if result.returncode == 0 or error not in output or "Traceback" in output:
                pytest.fail("Alembic did not fail with the expected safe diagnostic.", pytrace=False)
        elif result.returncode:
            pytest.fail("Alembic CLI command failed.", pytrace=False)
        return output

    async def revision_state() -> tuple[set[str], list[str]]:
        async with managed_engine(temporary_url) as engine, engine.connect() as connection:
            assert await connection.scalar(text("SELECT current_database()")) == name
            tables = set((await connection.scalars(text(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public'"
            ))).all())
            revisions = []
            if "alembic_version" in tables:
                revisions = list((await connection.scalars(text("SELECT version_num FROM alembic_version"))).all())
            print(f"Public tables: {sorted(tables)}; version rows: {revisions}")
            return tables, revisions

    async def check() -> None:
        async with managed_engine(local_database_url) as admin, admin.connect() as connection:
            await connection.execution_options(isolation_level="AUTOCOMMIT")
            await connection.exec_driver_sql(f"CREATE DATABASE {name} TEMPLATE template0")
            print(f"Created isolated database: {name}")
            try:
                assert "0001 (head)" in await cli("heads")
                assert "Rev: 0001 (head)" in await cli("show", "0001")
                assert await revision_state() == (set(), [])
                await cli("upgrade", "head")
                assert "0001 (head)" in await cli("current")
                assert await revision_state() == ({"alembic_version"}, ["0001"])

                await cli("downgrade", "base")
                assert not (await cli("current")).strip()
                tables, revisions = await revision_state()
                assert tables <= {"alembic_version"} and not revisions

                await cli("upgrade", "head")
                assert await revision_state() == ({"alembic_version"}, ["0001"])
                await cli("upgrade", "head")
                assert await revision_state() == ({"alembic_version"}, ["0001"])

                up = await cli("upgrade", "head", "--sql")
                down = await cli("downgrade", "0001:base", "--sql")
                assert "INSERT INTO alembic_version" in up and up.count("CREATE TABLE") == 1
                assert "DELETE FROM alembic_version" in down
                assert await revision_state() == ({"alembic_version"}, ["0001"])

                await cli("current", url=None, error="Set SERVICEWATCH_DATABASE_URL")
                invalid = urlsplit(wrong_dsn)._replace(scheme="mysql").geturl()
                await cli("current", url=invalid, error="Invalid ServiceWatch settings")
                await cli("current", url=wrong_dsn, error="Database migration failed")
                print("Expected failure diagnostics contained no raw URL or password.")
            finally:
                await connection.exec_driver_sql(f"DROP DATABASE {name}")
                assert await connection.scalar(
                    text("SELECT datname FROM pg_database WHERE datname = :name"), {"name": name},
                ) is None
                print(f"Dropped isolated database: {name}")

    run_integration(check())
