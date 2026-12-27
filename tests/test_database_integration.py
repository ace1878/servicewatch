import asyncio
import os
import secrets
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import SplitResult, unquote, urlsplit

import pytest
from fastapi import Request
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, async_sessionmaker

from api_scenarios import verify_monitor_api
from monitor_scenarios import verify_monitor_operations

from backend.app.config import Settings
from backend.app.database import create_database_engine, get_database_session
from backend.app.main import app, create_server_loop, lifespan
from backend.app.models import Base, CheckResult, Incident, Monitor, MonitorURLVersion
from backend.app.repositories.monitors import MonitorRepository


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


@pytest.mark.parametrize("scenario", ["valid", "conflict", "future", "oversized"])
def test_alembic_migrates_temporary_database(
    local_database_url: SplitResult, tmp_path: Path, scenario: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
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
        if any(secret in output for secret in (password, wrong_password, dsn, wrong_dsn, "legacy.invalid")):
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
                application_tables = {"monitors", "check_results", "incidents"}
                legacy_tables = application_tables | {"alembic_version"}
                current_tables = legacy_tables | {"monitor_url_versions"}
                head_tables = current_tables | {"destination_approvals"}
                assert "0005 (head)" in await cli("heads")
                assert "Parent: 0003" in await cli("show", "0004")
                assert "Parent: 0002" in await cli("show", "0003")
                assert "Rev: 0001" in await cli("show", "0001")
                assert "Parent: 0001" in await cli("show", "0002")
                assert await revision_state() == (set(), [])

                await cli("upgrade", "0001")
                assert (await cli("current")).strip() == "0001"
                assert await revision_state() == ({"alembic_version"}, ["0001"])
                await cli("upgrade", "0002")
                assert (await cli("current")).strip() == "0002"
                assert await revision_state() == (legacy_tables, ["0002"])
                async with managed_engine(temporary_url) as engine:
                    await seed_legacy_data(engine, scenario)
                    original = await core_rows(engine)

                if scenario in {"conflict", "future"}:
                    await cli("upgrade", "head", error="Database migration failed")
                    assert await revision_state() == (legacy_tables, ["0002"])
                    async with managed_engine(temporary_url) as engine:
                        assert await core_rows(engine) == original
                        await assert_version_objects_absent(engine)
                    print(f"Rejected {scenario} history safely. All original rows and 0002 preserved.")
                    return

                await cli("upgrade", "0003")
                assert await revision_state() == (current_tables, ["0003"])
                async with managed_engine(temporary_url) as engine:
                    assert await core_rows(engine) == original
                    await verify_backfill(engine)
                    if scenario == "oversized":
                        async with engine.begin() as conn:
                            await conn.execute(text("""
                                INSERT INTO monitor_url_versions (monitor_id, version, url)
                                SELECT id, 5, rpad('https://legacy.invalid/oversize', 2049, 'x') FROM monitors
                            """))
                    legacy_versions = await version_rows(engine)
                    catalog = await version_catalog(engine)
                    assert "ck_monitor_url_versions_url_length" not in catalog

                if scenario == "oversized":
                    await cli("upgrade", "0004", error="Database migration failed")
                    assert await revision_state() == (current_tables, ["0003"])
                    async with managed_engine(temporary_url) as engine:
                        assert await core_rows(engine) == original
                        assert await version_rows(engine) == legacy_versions
                        assert await version_catalog(engine) == catalog
                    print("Rejected 2049-byte legacy URL safely. 0003 data and constraints unchanged.")
                    return

                await cli("upgrade", "0004")
                assert (await cli("current")).strip() == "0004"
                assert await revision_state() == (current_tables, ["0004"])
                async with managed_engine(temporary_url) as engine:
                    assert await version_rows(engine) == legacy_versions
                    installed = await version_catalog(engine)
                    assert "octet_length(url) <= 2048" in installed.pop("ck_monitor_url_versions_url_length")
                    assert installed == catalog
                    assert await core_rows(engine) == original
                    await verify_backfill(engine)
                    assert await verify_core_data(engine) == (3, 13, 4)
                    await verify_repository(engine)
                    await verify_truncate_guard(engine)
                    assert [len(rows) for rows in (await core_rows(engine)).values()] == [5, 13, 4]
                    async with asyncio.timeout(45):
                        await verify_monitor_operations(engine)
                    async with asyncio.timeout(30):
                        await verify_monitor_api(engine, dsn, monkeypatch)
                    before_repeat = await core_rows(engine)
                    versions = await version_rows(engine)
                await cli("upgrade", "0005")
                assert await revision_state() == (head_tables, ["0005"])
                async with managed_engine(temporary_url) as engine, engine.begin() as conn:
                    assert await conn.scalar(text("SELECT count(*) FROM destination_approvals")) == 0
                    await inspect_core_schema(conn)
                    await conn.execute(text("""
                        INSERT INTO destination_approvals (monitor_id, url_version, url_snapshot, approved_at)
                        SELECT id, url_version, url, now() FROM monitors LIMIT 1
                    """))
                    assert await conn.scalar(text("SELECT count(*) FROM destination_approvals")) == 1
                await cli("downgrade", "0004")
                assert await revision_state() == (current_tables, ["0004"])
                async with managed_engine(temporary_url) as engine:
                    assert await core_rows(engine) == before_repeat
                    assert await version_rows(engine) == versions
                await cli("upgrade", "0005")
                async with managed_engine(temporary_url) as engine, engine.connect() as conn:
                    assert await conn.scalar(text("SELECT count(*) FROM destination_approvals")) == 0
                print("0004 -> 0005 -> 0004 -> 0005 preserved core and history. Zero grants after upgrade.")
                assert "No new upgrade operations detected" in await cli("check")

                await cli("upgrade", "head")
                async with managed_engine(temporary_url) as engine, engine.connect() as data_connection:
                    counts = [await data_connection.scalar(select(func.count()).select_from(model))
                              for model in (Monitor, CheckResult, Incident)]
                    assert counts == [7, 17, 8]
                    assert await core_rows(engine) == before_repeat
                    assert await version_rows(engine) == versions
                    print(f"Repeated head preserved data | monitors, checks, incidents = {counts}")

                await cli("downgrade", "0003")
                assert await revision_state() == (current_tables, ["0003"])
                async with managed_engine(temporary_url) as engine:
                    assert await version_catalog(engine) == catalog
                    assert await core_rows(engine) == before_repeat
                    assert await version_rows(engine) == versions
                    await verify_truncate_guard(engine)
                await cli("upgrade", "head")
                assert await revision_state() == (head_tables, ["0005"])
                async with managed_engine(temporary_url) as engine:
                    assert await core_rows(engine) == before_repeat
                    assert await version_rows(engine) == versions
                await cli("downgrade", "0002")
                assert await revision_state() == (legacy_tables, ["0002"])
                async with managed_engine(temporary_url) as engine:
                    await assert_version_objects_absent(engine)
                    assert await core_rows(engine) == before_repeat
                await cli("upgrade", "head")
                assert await revision_state() == (head_tables, ["0005"])
                async with managed_engine(temporary_url) as engine:
                    assert await core_rows(engine) == before_repeat
                    await verify_backfill(engine)
                print("Downgrade 0002 and re-upgrade preserved every core row.")

                await cli("downgrade", "0001")
                assert (await cli("current")).strip() == "0001"
                assert await revision_state() == ({"alembic_version"}, ["0001"])
                await cli("upgrade", "head")
                assert await revision_state() == (head_tables, ["0005"])
                await cli("downgrade", "base")
                assert not (await cli("current")).strip()
                tables, revisions = await revision_state()
                assert tables <= {"alembic_version"} and not revisions

                up = await cli("upgrade", "head", "--sql")
                limited = await cli("downgrade", "0004:0003", "--sql")
                partial = await cli("downgrade", "0004:0002", "--sql")
                down = await cli("downgrade", "0004:base", "--sql")
                assert "LOCK TABLE monitor_url_versions" in up and "octet_length(url) > 2048" in up
                assert "CHECK (octet_length(url) <= 2048)" in up
                for sql in (limited, partial, down):
                    assert "DROP CONSTRAINT ck_monitor_url_versions_url_length" in sql
                assert limited.count("DROP ") == 1
                assert up.count("CREATE TABLE") == 6 and "WHERE closed_at IS NULL" in up
                for fragment in (
                    "CREATE TABLE monitor_url_versions", "LOCK TABLE monitors", "FROM check_results",
                    "FROM incidents", "INSERT INTO monitor_url_versions", "DEFERRABLE INITIALLY DEFERRED",
                    "CREATE TRIGGER url_versions_append_only", "Conflicting or future URL version",
                ):
                    assert fragment in up
                for fk in ("fk_monitors_current_url", "fk_check_results_url", "fk_incidents_url"):
                    assert f"ADD CONSTRAINT {fk}" in up and f"DROP CONSTRAINT {fk}" in partial
                for sql in (partial, down):
                    assert "DROP TRIGGER url_versions_append_only" in sql
                    assert "DROP FUNCTION reject_url_version_change()" in sql
                    assert "DROP TABLE monitor_url_versions;" in sql
                assert partial.count("DROP TABLE") == 1
                for table in application_tables:
                    assert f"CREATE TABLE {table} (" in up and f"DROP TABLE {table};" in down
                assert down.index("DROP TABLE incidents;") < down.index("DROP TABLE check_results;") < down.index("DROP TABLE monitors;")
                assert "DELETE FROM alembic_version" in down
                assert await revision_state() == (tables, revisions)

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


async def seed_legacy_data(engine: AsyncEngine, scenario: str) -> None:
    async with engine.begin() as conn:
        monitor_id = await conn.scalar(text("""
            INSERT INTO monitors (name, url, url_version, config_generation, status)
            VALUES ('Legacy', 'https://legacy.invalid/current', 4, 8, 'down') RETURNING id
        """))
        await conn.execute(text("""
            INSERT INTO check_results
                (monitor_id, url_version, url_snapshot, config_generation, scheduled_at, completed_at, result, exclusion_reason)
            VALUES (:id, 1, 'https://legacy.invalid/check', 1, now(), now(), 'missed', 'url_changed')
        """), {"id": monitor_id})
        version = {"valid": 2, "oversized": 2, "conflict": 1, "future": 5}[scenario]
        await conn.execute(text("""
            INSERT INTO incidents (monitor_id, url_version, url_snapshot, opened_at, cause)
            VALUES (:id, :version, 'https://legacy.invalid/incident', now(), 'timeout')
        """), {"id": monitor_id, "version": version})
    print(f"Seeded 0002 fixture {scenario}: current=4, check=1, incident={version}.")


async def core_rows(engine: AsyncEngine) -> dict[str, list]:
    async with engine.connect() as conn:
        return {
            table: (await conn.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id")).all()
            for table in ("monitors", "check_results", "incidents")
        }


async def version_rows(engine: AsyncEngine) -> list:
    async with engine.connect() as conn:
        return (await conn.execute(
            select(MonitorURLVersion).order_by(MonitorURLVersion.monitor_id, MonitorURLVersion.version)
        )).all()


async def version_catalog(engine: AsyncEngine) -> dict[str, str]:
    async with engine.connect() as conn:
        rows = await conn.execute(text("""
            SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
            WHERE conrelid = 'monitor_url_versions'::regclass OR confrelid = 'monitor_url_versions'::regclass
            UNION ALL
            SELECT tgname, pg_get_triggerdef(oid) FROM pg_trigger
            WHERE tgrelid = 'monitor_url_versions'::regclass AND NOT tgisinternal AND tgenabled = 'O'
        """))
        catalog = dict(rows.all())
        assert "TRUNCATE" in catalog["url_versions_append_only"]
        return catalog


async def verify_truncate_guard(engine: AsyncEngine) -> None:
    before = await core_rows(engine), await version_rows(engine)
    async with engine.begin() as conn:
        with pytest.raises(IntegrityError) as caught:
            async with conn.begin_nested():
                await conn.execute(text("TRUNCATE monitors, monitor_url_versions, check_results, incidents"))
        error = caught.value.orig
        assert (error.sqlstate, error.diag.constraint_name) == ("23514", "url_versions_append_only")
    assert (await core_rows(engine), await version_rows(engine)) == before
    print("TRUNCATE rejected | 23514 | url_versions_append_only | all four tables preserved")


async def assert_version_objects_absent(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT to_regclass('public.monitor_url_versions')")) is None
        assert await conn.scalar(text("SELECT to_regprocedure('public.reject_url_version_change()')")) is None
        assert await conn.scalar(text("""
            SELECT count(*) FROM pg_constraint
            WHERE conname IN ('fk_monitors_current_url', 'fk_check_results_url', 'fk_incidents_url')
        """)) == 0


async def verify_backfill(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        rows = await conn.execute(text("""
            SELECT v.version, v.url FROM monitor_url_versions AS v
            JOIN monitors AS m ON m.id = v.monitor_id WHERE m.name = 'Legacy' ORDER BY v.version
        """))
        assert rows.all() == [
            (1, "https://legacy.invalid/check"), (2, "https://legacy.invalid/incident"),
            (4, "https://legacy.invalid/current"),
        ]
    print("Backfill verified: exact snapshots from all three sources, versions 1, 2, 4 only.")


async def verify_repository(engine: AsyncEngine) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    url = "https://repository.invalid/first"
    async with sessions() as session:
        repository = MonitorRepository(session)
        pending = await repository.create("Rollback", url)
        pending_id = pending.id
        assert await repository.get_url_version(pending_id, 1) is not None
        async with sessions() as observer:
            assert await observer.get(Monitor, pending_id) is None
        await session.rollback()
        assert await repository.get_by_id(pending_id) is None
        assert await repository.get_url_version(pending_id, 1) is None
        assert await repository.get_for_update(pending_id) is None

        active = await repository.create("Visible", url, 90)
        archived = await repository.create("Archived", url)
        archived.lifecycle = "archived"
        await session.commit()
        print("Repository flushes are caller-owned: rollback removed both rows; caller commit succeeded.")

    async with sessions() as session, session.begin():
        repository = MonitorRepository(session)
        stored = await repository.get_by_id(active.id)
        assert stored is not None and stored.interval_seconds == 90
        assert (stored.url_version, stored.config_generation) == (1, 1)
        first = await repository.get_url_version(active.id, 1)
        assert first is not None and first.url == stored.url == url and first.created_at.utcoffset() is not None
        assert (await repository.get_by_id(archived.id)).lifecycle == "archived"
        visible = [row.id for row in await repository.list_monitors()]
        assert len(visible) == 4 and visible == sorted(visible) and visible[-1] == active.id
        assert [row.id for row in await repository.list_monitors(include_archived=True, limit=100)] == [
            *visible, archived.id,
        ]
        assert [row.id for row in await repository.list_monitors(limit=1, offset=1)] == visible[1:2]
        assert await repository.list_monitors(offset=5) == []
        assert await repository.get_url_version(active.id, 2) is None

        legacy = visible[0]
        session.add(MonitorURLVersion(monitor_id=legacy, version=5, url="https://legacy.invalid/check"))
        await session.flush()
        history = await repository.list_url_versions(legacy)
        assert [row.version for row in history] == [1, 2, 4, 5]
        assert history[0].url == history[-1].url
        assert await repository.list_url_versions(legacy, limit=1, offset=2) == [history[2]]
        assert await repository.get_url_version(legacy, 3) is None
        assert await session.scalar(select(CheckResult.url_snapshot).where(CheckResult.monitor_id == legacy)) == history[0].url
        assert await session.scalar(select(Incident.url_snapshot).where(Incident.monitor_id == legacy)) == history[1].url
        print("Committed rows, archived access, stable pagination, URL reuse and independent histories verified.")

        for operation, state, constraint in (
            ("INSERT INTO monitor_url_versions (monitor_id, version, url) VALUES (:id, 1, 'duplicate')",
             "23505", "pk_monitor_url_versions"),
            ("INSERT INTO monitor_url_versions (monitor_id, version, url) VALUES (:id, 0, 'bad')",
             "23514", "ck_monitor_url_versions_positive_version"),
            ("INSERT INTO monitor_url_versions (monitor_id, version, url) VALUES (:id, 2, '')",
             "23514", "ck_monitor_url_versions_url_not_blank"),
            ("UPDATE monitor_url_versions SET url = 'changed' WHERE monitor_id = :id",
             "23514", "url_versions_append_only"),
            ("UPDATE monitor_url_versions SET version = 2 WHERE monitor_id = :id",
             "23514", "url_versions_append_only"),
            ("DELETE FROM monitor_url_versions WHERE monitor_id = :id",
             "23514", "url_versions_append_only"),
        ):
            with pytest.raises(IntegrityError) as caught:
                async with session.begin_nested():
                    await session.execute(text(operation), {"id": active.id})
            error = caught.value.orig
            assert (error.sqlstate, error.diag.constraint_name) == (state, constraint)
            print(f"Version {operation.split()[0]} rejected | SQLSTATE {state} | {constraint}")

    for version, value in ((1, "https://wrong.invalid"), (99, url), (2, history[1].url)):
        async with sessions() as session:
            target = await session.get(Monitor, active.id)
            target.url_version, target.url = version, value
            await session.flush()
            with pytest.raises(IntegrityError) as caught:
                await session.commit()
            error = caught.value.orig
            assert (error.sqlstate, error.diag.constraint_name) == ("23503", "fk_monitors_current_url")
            await session.rollback()
            print(f"Deferred monitor FK: flush succeeded, commit rejected version {version} (23503).")

    async with sessions() as owner, sessions() as contender:
        locked = await MonitorRepository(owner).get_for_update(active.id)
        assert locked is not None and (locked.url_version, locked.url) == (1, url)
        await contender.execute(text("SET LOCAL lock_timeout = '300ms'"))
        with pytest.raises(DBAPIError) as blocked:
            await MonitorRepository(contender).get_for_update(active.id)
        assert blocked.value.orig.sqlstate == "55P03"
        await contender.rollback()
        await owner.commit()
        await contender.execute(text("SET LOCAL lock_timeout = '300ms'"))
        assert await MonitorRepository(contender).get_for_update(active.id) is not None
        print("FOR UPDATE: independent session timed out (55P03); acquired after owner commit.")


async def inspect_core_schema(connection: AsyncConnection) -> None:
    columns = await connection.execute(text("""
        SELECT table_name, column_name, data_type, is_nullable,
               column_default, is_identity, identity_generation
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name IN ('monitors', 'check_results', 'incidents', 'monitor_url_versions', 'destination_approvals')
        ORDER BY table_name, ordinal_position
    """))
    actual_columns = {(row.table_name, row.column_name): row for row in columns}
    assert set(actual_columns) == {
        (table.name, column.name) for table in Base.metadata.tables.values() for column in table.columns
    }
    for table in Base.metadata.tables.values():
        for column in table.columns:
            row = actual_columns[table.name, column.name]
            assert row.data_type == column.type.compile(dialect=connection.dialect).lower()
            expected_default = (
                str(column.server_default.arg) if column.server_default is not None and column.identity is None else None
            )
            actual_default = row.column_default.removesuffix("::text") if row.column_default is not None else None
            assert actual_default == expected_default
            assert (row.is_nullable == "YES") is column.nullable
            assert (row.is_identity == "YES") is (column.identity is not None)
            print("COLUMN", *row, sep=" | ")

    constraints = await connection.execute(text("""
        SELECT rel.relname, c.conname, c.contype::text, pg_get_constraintdef(c.oid)
        FROM pg_constraint AS c
        JOIN pg_class AS rel ON rel.oid = c.conrelid
        JOIN pg_namespace AS ns ON ns.oid = rel.relnamespace
        WHERE ns.nspname = 'public' AND rel.relname IN ('monitors', 'check_results', 'incidents', 'monitor_url_versions', 'destination_approvals')
              AND c.contype IN ('p', 'f', 'u', 'c')
        ORDER BY rel.relname, c.conname
    """))
    actual_constraints = {row[1]: row[3] for row in constraints}
    assert actual_constraints.keys() == {
        c.name for table in Base.metadata.tables.values() for c in table.constraints
    }
    for name, definition in actual_constraints.items():
        if name == "fk_monitors_current_url":
            assert "DEFERRABLE INITIALLY DEFERRED" in definition
        elif name.startswith("fk_"):
            assert "ON DELETE RESTRICT" in definition
        print(f"CONSTRAINT | {name} | {definition}")

    indexes = await connection.execute(text("""
        SELECT indexname, indexdef
        FROM pg_indexes
        WHERE schemaname = 'public' AND tablename IN ('monitors', 'check_results', 'incidents', 'monitor_url_versions', 'destination_approvals')
        ORDER BY indexname
    """))
    definitions = {name: definition for name, definition in indexes}
    assert definitions.keys() == (
        {idx.name for table in Base.metadata.tables.values() for idx in table.indexes}
        | {"pk_monitors", "pk_check_results", "pk_incidents", "uq_check_results_monitor_id_config_generation_scheduled_at"}
        | {"pk_monitor_url_versions", "uq_monitor_url_versions_monitor_id_version_url", "pk_destination_approvals"}
    )
    assert "CREATE UNIQUE INDEX" in definitions["uq_incidents_open_monitor"]
    assert "closed_at IS NULL" in definitions["uq_incidents_open_monitor"]
    assert "closed_at IS NOT NULL" in definitions["ix_incidents_closed_at_id"]
    assert "next_check_at IS NOT NULL" in definitions["ix_monitors_next_check_at_id"]
    for name, definition in definitions.items():
        print(f"INDEX | {name} | {definition}")


async def verify_core_data(engine: AsyncEngine) -> tuple[int, int, int]:
    url = "https://example.invalid/health"
    local_time = datetime(2026, 1, 2, 12, tzinfo=timezone(timedelta(hours=9)))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        async def rejected(
            row: Monitor | CheckResult | Incident,
            constraint: str,
            state: str = "23514",
            *,
            label: str | None = None,
        ) -> None:
            with pytest.raises(IntegrityError) as caught:
                async with session.begin_nested():
                    session.add(row)
                    await session.flush()
            error = caught.value.orig
            assert (error.sqlstate, error.diag.constraint_name) == (state, constraint)
            assert await session.scalar(text("SELECT 1")) == 1
            case = f"{label} | " if label else ""
            print(f"REJECTED | {case}SQLSTATE {state} | {constraint} | session usable after rollback")

        repository = MonitorRepository(session)
        monitor = await repository.create("Primary", url)
        other = await repository.create("Primary", url)
        assert (monitor.interval_seconds, monitor.lifecycle, monitor.status) == (60, "active", "unknown")
        assert (monitor.url_version, monitor.config_generation) == (1, 1)
        assert (monitor.consecutive_successes, monitor.consecutive_failures) == (0, 0)
        assert monitor.last_valid_check_at is None and monitor.next_check_at is None
        assert monitor.created_at.utcoffset() is not None
        assert monitor.updated_at.utcoffset() is not None
        print("ORM defaults | interval=60 | lifecycle=active | status=unknown | versions=1/1 | streaks=0/0")

        for attrs, code in (
            ({"interval_seconds": 29}, "min_interval"), ({"status": "paused"}, "status"),
            ({"lifecycle": "down"}, "lifecycle"), ({"consecutive_successes": -1}, "valid_streaks"),
            ({"consecutive_successes": 1, "consecutive_failures": 1}, "valid_streaks"),
            ({"url_version": 0}, "positive_versions"),
        ):
            await rejected(Monitor(name="Invalid", url=url, **attrs), "ck_monitors_" + code)

        def result_at(offset: int, **override: object) -> CheckResult:
            instant = local_time + timedelta(seconds=offset)
            values = {
                "monitor_id": monitor.id, "url_version": 1, "url_snapshot": url,
                "config_generation": 1, "scheduled_at": instant,
                "started_at": instant, "completed_at": instant + timedelta(milliseconds=5),
                "result": "success", "http_status": 204, "response_time_ms": 2, "elapsed_ms": 5,
            }
            values.update(override)
            return CheckResult(**values)

        success = result_at(0, exclusion_reason="config_changed")
        http_failure = result_at(1, result="failure", http_status=503, failure_reason="http_status")
        network_failure = result_at(
            2, result="failure", failure_reason="timeout", http_status=None, response_time_ms=None,
        )
        blocked = result_at(3, result="blocked", http_status=None, response_time_ms=None, started_at=None, elapsed_ms=None)
        missed = result_at(4, result="missed", http_status=None, response_time_ms=None, started_at=None, elapsed_ms=None)
        cases = [
            ("success excluded", success), ("HTTP failure", http_failure),
            ("timeout with no status", network_failure), ("blocked", blocked), ("missed before start", missed),
            ("success eligible", result_at(5)),
            *[
                (
                    reason,
                    result_at(offset, result="failure", failure_reason=reason, http_status=None, response_time_ms=None),
                )
                for offset, reason in enumerate(("dns_error", "connection_error", "tls_error"), start=6)
            ],
            ("timeout with partial status", result_at(
                9, result="failure", failure_reason="timeout", http_status=200, response_time_ms=None,
            )),
            ("header limit with partial status", result_at(
                10, result="failure", failure_reason="header_limit", http_status=206, response_time_ms=None,
            )),
            ("header limit with no status", result_at(
                11, result="failure", failure_reason="header_limit", http_status=None, response_time_ms=None,
            )),
            ("missed after start", result_at(
                12, result="missed", http_status=None, response_time_ms=None, elapsed_ms=None,
            )),
        ]
        session.add_all([row for _, row in cases])
        await session.flush()
        stored = (await session.execute(
            select(
                CheckResult.result, CheckResult.failure_reason, CheckResult.http_status,
                CheckResult.response_time_ms, CheckResult.elapsed_ms, CheckResult.started_at,
                CheckResult.exclusion_reason,
            ).where(CheckResult.monitor_id == monitor.id).order_by(CheckResult.id)
        )).all()
        assert len(stored) == len(cases)
        for (label, row), persisted in zip(cases, stored, strict=True):
            assert tuple(persisted) == (
                row.result, row.failure_reason, row.http_status, row.response_time_ms,
                row.elapsed_ms, row.started_at, row.exclusion_reason,
            )
            print(f"ACCEPTED | {label} | result={row.result} | reason={row.failure_reason} "
                  f"| HTTP={row.http_status} | response_ms={row.response_time_ms} | elapsed_ms={row.elapsed_ms} "
                  f"| started={row.started_at is not None} | excluded={row.exclusion_reason}")
        eligible = await session.scalars(
            select(CheckResult.result).where(
                CheckResult.result.in_(("success", "failure")), CheckResult.exclusion_reason.is_(None),
            ).where(CheckResult.monitor_id == monitor.id).order_by(CheckResult.id)
        )
        assert list(eligible) == ["failure", "failure", "success", *["failure"] * 6]
        await session.execute(text("SET LOCAL TIME ZONE 'America/New_York'"))
        await session.refresh(success)
        assert success.scheduled_at.utcoffset() is not None
        assert success.scheduled_at.astimezone(timezone.utc) == local_time.astimezone(timezone.utc)
        print(f"Timestamp round trip | input {local_time.isoformat()} | read {success.scheduled_at.isoformat()}")

        for attrs, code in (
            ({"response_time_ms": -1}, "nonnegative_response_time"),
            ({"elapsed_ms": -1, "response_time_ms": None, "result": "failure", "failure_reason": "timeout"}, "nonnegative_elapsed"),
            ({"http_status": 600, "response_time_ms": None, "result": "failure", "failure_reason": "timeout"}, "http_status_range"),
            ({"response_time_ms": 6}, "response_within_elapsed"),
            ({"http_status": None}, "outcome_fields"),
            ({"result": "failure", "failure_reason": "http_status"}, "outcome_fields"),
            ({"exclusion_reason": "unrecognized"}, "exclusion_reason"),
        ):
            await rejected(result_at(10, **attrs), "ck_check_results_" + code)
        for reason in ("dns_error", "connection_error", "tls_error"):
            await rejected(
                result_at(20, result="failure", failure_reason=reason, response_time_ms=None),
                "ck_check_results_outcome_fields", label=f"{reason} with HTTP status",
            )
        for reason in ("dns_error", "timeout", "header_limit"):
            await rejected(
                result_at(20, result="failure", failure_reason=reason, http_status=None),
                "ck_check_results_outcome_fields", label=f"{reason} with response time",
            )
        await rejected(
            result_at(20, result="failure", failure_reason="dns_error"),
            "ck_check_results_outcome_fields", label="DNS failure with 204 and response time",
        )
        await rejected(
            result_at(20, elapsed_ms=None),
            "ck_check_results_outcome_fields", label="success with response time and no elapsed time",
        )
        await rejected(result_at(21, monitor_id=-1), "fk_check_results_monitor_id_monitors", "23503")
        await rejected(result_at(0), "uq_check_results_monitor_id_config_generation_scheduled_at", "23505")

        def incident(monitor_id: int, **override: object) -> Incident:
            values = {"monitor_id": monitor_id, "url_version": 1, "url_snapshot": url,
                      "opened_at": local_time, "cause": "timeout"}
            values.update(override)
            return Incident(**values)

        for version, snapshot in ((1, "https://wrong.invalid"), (99, url), (2, "https://legacy.invalid/incident")):
            await rejected(
                result_at(30, url_version=version, url_snapshot=snapshot), "fk_check_results_url", "23503",
            )
            await rejected(
                incident(monitor.id, url_version=version, url_snapshot=snapshot), "fk_incidents_url", "23503",
            )

        first, second = incident(monitor.id), incident(other.id)
        session.add_all([first, second])
        await session.flush()
        await rejected(incident(monitor.id), "uq_incidents_open_monitor", "23505")
        await rejected(incident(-1), "fk_incidents_monitor_id_monitors", "23503")
        for attrs, code in (
            ({"closure_reason": "recovered"}, "closure_fields"),
            ({"closed_at": local_time}, "closure_fields"),
            ({"closed_at": local_time, "closure_reason": "unknown"}, "closure_fields"),
            ({"closed_at": local_time - timedelta(seconds=1), "closure_reason": "recovered"}, "closed_after_open"),
        ):
            await rejected(incident(monitor.id, **attrs), "ck_incidents_" + code)
        first.closed_at = local_time + timedelta(seconds=30)
        first.closure_reason = "recovered"
        await session.flush()
        reopened = incident(monitor.id, opened_at=local_time + timedelta(seconds=60))
        session.add(reopened)
        await session.flush()
        print("Open incident enforced per monitor; another incident opened after recovery.")

        with pytest.raises(IntegrityError) as caught:
            async with session.begin_nested():
                await session.execute(delete(Monitor).where(Monitor.id == other.id))
        assert caught.value.orig.sqlstate == "23001"
        assert caught.value.orig.diag.constraint_name == "fk_incidents_monitor_id_monitors"
        print("REJECTED | SQLSTATE 23001 | direct monitor delete with history")
        assert await session.scalar(text("SELECT 1")) == 1

        await session.execute(delete(CheckResult).where(CheckResult.id == success.id))
        await session.refresh(first)
        assert (first.url_snapshot, first.url_version, first.cause, first.closure_reason) == (
            url, 1, "timeout", "recovered",
        )
        assert first.opened_at == local_time and first.closed_at - first.opened_at == timedelta(seconds=30)
        print("Deleted a check result; independent incident history retained.")

    async with sessions() as session:
        reloaded = await session.get(Monitor, monitor.id)
        assert reloaded is not None and (reloaded.name, reloaded.url) == ("Primary", url)
        return tuple([await session.scalar(select(func.count()).select_from(model))
                      for model in (Monitor, CheckResult, Incident)])
