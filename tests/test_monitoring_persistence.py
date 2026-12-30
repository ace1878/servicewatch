"""Opt-in locking and transaction proofs in a new migrated database only."""

import asyncio
import os
import subprocess
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.app.checks.contracts import CheckOutcome
from backend.app.checks.engine import current_check_deadline
from backend.app.models import CheckResult, Incident, Monitor
from backend.app.repositories.incidents import IncidentRepository
from backend.app.repositories.monitors import MonitorRepository
from backend.app.services.approvals import ApprovalService
from backend.app.services.dispatcher import Dispatcher
from backend.app.services.monitors import MonitorService
from backend.app.services.worker import MonitoringWorker
from admin_scenarios import verify_admin
from lifecycle_scenarios import verify_lifecycle
from approval_scenarios import verify_approvals
from test_database_integration import local_database_url, managed_engine, run_integration
from test_http_transport import OK, Script
from test_resolver import URL as DNS_URL, V4


URL = "https://8.8.8.8/probe"
OTHER = "https://8.8.4.4/other"
STEP = timedelta(seconds=60)


def test_atomic_monitoring(local_database_url, tmp_path, monkeypatch):
    name = "servicewatch_dispatch_" + uuid.uuid4().hex
    isolated = local_database_url._replace(path="/" + name)
    config = Path(__file__).resolve().parents[1] / "alembic.ini"

    async def cli(*args):
        url = isolated._replace(query="hostaddr=127.0.0.1&connect_timeout=5")
        result = await asyncio.to_thread(
            subprocess.run, [sys.executable, "-W", "error", "-m", "alembic", "-c", str(config), *args],
            env=dict(os.environ, SERVICEWATCH_DATABASE_URL=url.geturl()), cwd=tmp_path,
            capture_output=True, timeout=30,
        )
        assert result.returncode == 0
        return result.stdout + result.stderr

    async def check():
        async with managed_engine(local_database_url) as admin, admin.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.exec_driver_sql(f"CREATE DATABASE {name} TEMPLATE template0")
            print("Created isolated database:", name)
            try:
                await cli("upgrade", "head")
                async with managed_engine(isolated) as engine:
                    async with engine.connect() as current:
                        assert await current.scalar(text("SELECT current_database()")) == name
                        assert await current.scalar(text("SELECT version_num FROM alembic_version")) == "0005"
                    async with asyncio.timeout(30):
                        await verify_lifecycle(isolated, monkeypatch)
                    async with asyncio.timeout(45):
                        await exercise(engine, monkeypatch)
                    async with asyncio.timeout(30):
                        await verify_approvals(engine, monkeypatch)
                    async with asyncio.timeout(25):
                        await exercise_worker(engine, monkeypatch)
                    async with asyncio.timeout(30):
                        await verify_admin(engine, monkeypatch)
                    assert engine.pool.checkedout() == 0
                assert b"No new upgrade operations detected" in await cli("check")
                print("Revision 0005, no drift, no sessions checked out.")
            finally:
                await conn.exec_driver_sql(f"DROP DATABASE {name}")
                print("Dropped isolated database:", name)

    run_integration(check())


async def exercise_worker(engine, monkeypatch):
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    # Earlier than all other fixture schedules in this disposable DB.
    now = datetime(2010, 1, 1, tzinfo=UTC)
    async with sessions.begin() as session:
        target = await MonitorService(session).create("worker", DNS_URL)
        mid = target.id
        target.next_check_at = now

    async def cycle(cancel=False):
        nonlocal now
        owner = Dispatcher.from_database(sessions, clock=lambda: now)
        worker = MonitoringWorker(sessions, 5)
        idle, flushed = asyncio.Event(), asyncio.Event()
        add = IncidentRepository.add

        async def after_insert(repo, incident):
            await add(repo, incident)
            await repo.session.flush()
            assert cancel
            flushed.set()
            async with asyncio.timeout(5):
                await asyncio.Future()

        async def delay():
            idle.set()
            await worker._stop.wait()

        with (
            patch.object(Dispatcher, "from_database", return_value=owner),
            patch.object(worker, "_poll_delay", delay),
            patch.object(IncidentRepository, "add", after_insert),
        ):
            await worker.start()
            try:
                if cancel:
                    await flushed.wait()
                    task = owner._tasks[mid]
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                await idle.wait()
            finally:
                await worker.aclose()
        assert worker.released and not owner._tasks and engine.pool.checkedout() == 0
        now += STEP

    script = Script(monkeypatch, OK + b"\r\n", b"HTTP/1.1 503 Down\r\n\r\n")
    with patch("socket.getaddrinfo", return_value=[V4]) as dns:
        await cycle()
        assert not dns.called and not script.opens
        async with sessions.begin() as session:
            assert await ApprovalService(session).approve(mid, 1)
        await cycle()
        async with sessions.begin() as session:
            current = await session.get(Monitor, mid)
            assert current.status == "up" and current.last_valid_check_at is not None
            last = current.last_valid_check_at
            assert current.consecutive_successes == 1
            current.consecutive_successes = 0
            current.consecutive_failures = 2
        await cycle(cancel=True)
        assert dns.call_count == script.closes == len(script.opens) == 2
    async with sessions() as session:
        current = await session.get(Monitor, mid)
        assert current.status == "up" and current.consecutive_failures == 2
        assert current.last_valid_check_at == last
        rows = await session.scalars(select(CheckResult.result).where(
            CheckResult.monitor_id == mid,
        ).order_by(CheckResult.scheduled_at))
        assert list(rows) == ["blocked", "success"]
        assert await session.scalar(select(Incident).where(Incident.monitor_id == mid)) is None
    print("Worker blocked without DNS, approved success, cancelled incident flush rolled back. Pool empty.")


async def exercise(engine, monkeypatch):
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime(2030, 1, 1, tzinfo=UTC)
    approved = {}

    async def provider(session, mid, version):
        assert session.in_transaction()
        return approved.get((mid, version))

    owner = Dispatcher(sessions, provider, active=1, waiting=0, clock=lambda: now)
    service = owner._service

    async def create():
        async with sessions.begin() as session:
            monitor = await MonitorService(session).create("day24", URL)
            monitor.next_check_at = now
            approved[monitor.id, 1] = URL
            return monitor.id

    async def state(mid):
        async with sessions() as session:
            current = await session.get(Monitor, mid)
            rows = await session.scalars(select(CheckResult).where(
                CheckResult.monitor_id == mid,
            ).order_by(CheckResult.scheduled_at))
            incidents = await session.scalars(select(Incident).where(Incident.monitor_id == mid))
            return current, list(rows), list(incidents)

    def outcome(success=False):
        return CheckOutcome(
            None if success else "http_status", 200 if success else 503, 2, 9, now, now,
        )

    async def advance(mid):
        nonlocal now
        now += STEP
        job = await service._claim(mid)
        assert job is not None
        return job

    async def race(job, count, modify=None):
        # Keep the writer lock until independent DB connections really block.
        async with sessions() as writer, asyncio.TaskGroup() as tasks:
            row = await MonitorRepository(writer).get_for_update(job.monitor_id)
            if modify:
                await modify(writer, row)
            pids = asyncio.Queue()
            lock = MonitorRepository.get_for_update

            async def observe(repo, key):
                pids.put_nowait(await repo.session.scalar(text("SELECT pg_backend_pid()")))
                return await lock(repo, key)

            root = await writer.scalar(text("SELECT pg_backend_pid()"))
            with patch.object(MonitorRepository, "get_for_update", observe):
                attempts = [tasks.create_task(service._record(job, outcome())) for _ in range(count)]
                async with asyncio.timeout(8):
                    waiters = {await pids.get() for _ in attempts}
                    assert len(waiters) == count and root not in waiters
                    # A second tuple waiter may queue behind the first waiter.
                    reachable = {root}
                    while not waiters <= reachable:
                        assert not any(t.done() for t in attempts)
                        for pid in waiters - reachable:
                            blockers = await writer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": pid})
                            if reachable.intersection(blockers):
                                print("Observed wait edge", pid, "->", blockers)
                                reachable.add(pid)
            await writer.commit()
        return sorted(t.result() for t in attempts)

    try:
        mid = await create()
        script = Script(monkeypatch, OK + b"\r\n")
        script.stall = "write"
        tasks = await owner.dispatch_due()
        assert list(tasks) == [mid]
        await script.entered.wait()
        assert engine.pool.checkedout() == 0
        assert not await owner.dispatch_due()
        # Cancellation consumes the reservation without counting an outage.
        tasks[mid].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[mid]
        assert not await owner.dispatch_due() and not (await state(mid))[1]
        now += STEP
        script = Script(monkeypatch, OK + b"\r\n")
        tasks = await owner.dispatch_due()
        assert await tasks[mid] == "success" and len(script.opens) == 1
        current, rows, _ = await state(mid)
        assert current.status == "up" and rows[0].response_time_ms is not None
        assert rows[0].url_snapshot == URL and rows[0].config_generation == rows[0].url_version == 1
        print("Real claim, unlocked I/O, cancellation, no replay and atomic successful dispatch.")

        for _ in range(2):
            assert await service._record(await advance(mid), outcome()) == "failure"
        job = await advance(mid)
        approved.clear()
        assert await service._record(job, outcome()) == "blocked"
        approved[mid, 1] = URL
        # Cross the engine deadline just after the real approval transaction exits.
        job = await advance(mid)
        previous = (await state(mid))[0].last_valid_check_at
        begin = sessions.begin
        loop = asyncio.get_running_loop()
        script = Script(monkeypatch)
        with monkeypatch.context() as boundary:
            @asynccontextmanager
            async def expire_on_exit():
                async with begin() as session:
                    yield session
                deadline = current_check_deadline()
                assert deadline is not None and engine.pool.checkedout() == 0
                boundary.setattr(loop, "time", lambda: deadline)

            boundary.setattr(sessions, "begin", expire_on_exit)
            observation = await service._exchange(job)
        assert observation == "missed" and not script.opens
        assert await service._record(job, observation) == "missed"
        current, rows, incidents = await state(mid)
        assert rows[-1].scheduled_at == job.scheduled_at and rows[-1].exclusion_reason is None
        assert current.last_valid_check_at == previous and current.consecutive_successes == 0
        assert current.consecutive_failures == 2 and current.status == "up" and not incidents
        assert [r.result for r in rows[-2:]] == ["blocked", "missed"]
        assert all(r.response_time_ms is r.http_status is r.failure_reason is None for r in rows[-2:])
        print("Approval deadline persisted missed. Still up, two failures, unchanged last valid time, zero incidents.")

        job = await advance(mid)
        assert await race(job, 2) == ["duplicate", "failure"]
        current, rows, incidents = await state(mid)
        assert len(rows) == 6 and current.status == "down" and current.consecutive_failures == 3
        incident, = incidents
        assert incident.closed_at is None and incident.cause == "http_status"
        assert incident.opened_at == now and incident.url_snapshot == URL
        print("pg_blocking_pids confirmed two independent waiters. One failure, one duplicate, one incident.")
        assert await service._record(await advance(mid), outcome(True)) == "success"
        current, rows, incidents = await state(mid)
        assert current.status == "down" and current.consecutive_successes == 1
        assert current.consecutive_failures == 0 and incidents[0].closed_at is None

        job = await advance(mid)
        close = IncidentRepository.close

        async def fail_after_flush(repo, *args):
            await close(repo, *args)
            raise RuntimeError("rollback probe")

        with patch.object(IncidentRepository, "close", fail_after_flush):
            with pytest.raises(RuntimeError, match="rollback probe"):
                await service._record(job, outcome(True))
        current, rows, incidents = await state(mid)
        assert len(rows) == 7 and current.status == "down" and current.consecutive_successes == 1
        assert current.last_valid_check_at == now - STEP and incidents[0].closed_at is None
        assert await service._record(job, outcome(True)) == "success"
        current, rows, incidents = await state(mid)
        assert current.status == "up" and incidents[0].closure_reason == "recovered"
        assert incidents[0].closed_at == now and len(rows) == 8
        print("Rollback after incident close flush restored result count, monitor and incident. Recovery at two.")

        old = await advance(mid)
        newer = await advance(mid)
        assert await service._record(newer, outcome(True)) == "success"
        assert await service._record(old, outcome()) == "superseded"
        current, rows, incidents = await state(mid)
        assert len(rows) == 9 and current.consecutive_failures == 0 and current.status == "up"
        assert await service._record(newer, outcome()) == "duplicate"
        print("Newer result first. Older and duplicate attempts cannot change history or state.")

        now += STEP
        async with asyncio.TaskGroup() as claimants:
            contenders = [claimants.create_task(service._claim(mid)) for _ in range(2)]
        reserved, = [task.result() for task in contenders if task.result() is not None]
        assert reserved.scheduled_at == now
        await advance(mid)
        assert await service._record(reserved, outcome()) == "superseded"
        assert len((await state(mid))[1]) == 9
        print("One reservation from two claims. A newer unrecorded claim also fences the old owner.")

        for change in ("paused", "archived", "generation", "url", "aba"):
            mid = await create()
            async with sessions.begin() as session:
                m = await MonitorRepository(session).get_for_update(mid)
                m.consecutive_failures = 2
            job = await service._claim(mid)
            assert job is not None

            async def modify(session, m):
                if change in ("url", "aba"):
                    svc = MonitorService(session, clock=lambda: now)
                    await svc.change_url(mid, OTHER)
                    if change == "aba":
                        await svc.change_url(mid, URL)
                else:
                    m.config_generation += 1
                    if change != "generation":
                        m.lifecycle = change
                        m.next_check_at = None

            assert await race(job, 1, modify) == ["excluded"]
            current, rows, incidents = await state(mid)
            assert len(rows) == 1 and not incidents and current.status == "unknown"
            assert rows[0].url_version == rows[0].config_generation == 1 and rows[0].url_snapshot == URL
            if change in ("url", "aba"):
                assert current.url_version == (3 if change == "aba" else 2)
                assert current.consecutive_failures == 0 and rows[0].exclusion_reason == "url_changed"
            else:
                assert current.consecutive_failures == 2
                assert rows[0].exclusion_reason == ("config_changed" if change == "generation" else "monitor_" + change)
            assert current.last_valid_check_at is None
            print("Locked configuration race:", change, rows[0].exclusion_reason)

        mid = await create()
        for _ in range(3):
            assert await service._record(await advance(mid), outcome()) == "failure"
        late = await advance(mid)
        async with sessions.begin() as session:
            await MonitorService(session, clock=lambda: now).change_url(mid, OTHER)
        assert await service._record(late, outcome()) == "excluded"
        current, rows, incidents = await state(mid)
        assert len(incidents) == 1 and incidents[0].closure_reason == "url_changed"
        assert current.status == "unknown" and not current.consecutive_failures
        assert rows[-1].exclusion_reason == "url_changed"
        print("URL transition closed original incident. Late response cannot reopen it.")

        # Return the simulated response only after a separately committed URL change.
        mid = await create()
        entered, release = asyncio.Event(), asyncio.Event()
        script = Script(monkeypatch, OK + b"\r\n")
        original = script.read

        async def delayed(limit):
            entered.set()
            await release.wait()
            return await original(limit)

        script.read = delayed
        async with asyncio.TaskGroup() as group:
            active = group.create_task(service._execute(mid))
            await entered.wait()
            assert engine.pool.checkedout() == 0
            async with sessions.begin() as session:
                await MonitorService(session, clock=lambda: now).change_url(mid, OTHER)
            release.set()
        assert active.result() == "excluded"
        current, rows, _ = await state(mid)
        assert current.status == "unknown" and rows[0].exclusion_reason == "url_changed"
        assert rows[0].url_snapshot == URL and rows[0].result == "success"
        print("Engine exchange raced committed URL change, kept history without changing live state.")
    finally:
        await owner.aclose()
