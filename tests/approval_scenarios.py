"""Real transactions in test_atomic_monitoring's disposable database."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.app.checks.engine import current_check_deadline
from backend.app.models import CheckResult, DestinationApproval, Incident, Monitor
from backend.app.repositories.incidents import IncidentRepository
from backend.app.repositories.monitors import MonitorRepository
from backend.app.services.approvals import ApprovalService, approved_url
from backend.app.services.dispatcher import Dispatcher
from backend.app.services.monitors import MonitorService
from test_http_transport import OK, Script
from test_resolver import URL, V4


async def behind_writer(writer, operation):
    """Commit only after PostgreSQL confirms the second transaction is waiting."""
    root = await writer.scalar(text("SELECT pg_backend_pid()"))
    waiting = asyncio.Queue()
    lock = MonitorRepository.get_for_update

    async def observe(repo, key):
        waiting.put_nowait(await repo.session.scalar(text("SELECT pg_backend_pid()")))
        return await lock(repo, key)

    async with asyncio.timeout(8):
        with patch.object(MonitorRepository, "get_for_update", observe):
            task = asyncio.create_task(operation)
            try:
                pid = await waiting.get()
                assert pid != root
                while root not in await writer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": pid}):
                    assert not task.done()
                print("Approval monitor lock waiter", pid, "blocked by", root)
                await writer.commit()
                return await task
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)


async def verify_approvals(engine, monkeypatch):
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    # Earlier than other scenario schedules so the dispatch pass selects only this row.
    now = datetime(2020, 1, 1, tzinfo=UTC)
    async with sessions.begin() as session:
        monitor = await MonitorService(session).create("approval", URL)
        mid = monitor.id
        monitor.next_check_at = now
        monitor.status = "up"
        monitor.consecutive_failures = 2
        assert await approved_url(session, mid, 1) is None

    async def approve():
        async with sessions.begin() as session:
            return await ApprovalService(session).approve(mid, 1)

    async def state():
        async with sessions() as session:
            current = await session.get(Monitor, mid)
            rows = await session.scalars(select(CheckResult).where(
                CheckResult.monitor_id == mid,
            ).order_by(CheckResult.scheduled_at))
            assert await session.scalar(select(Incident).where(Incident.monitor_id == mid)) is None
            return current, [row.result for row in rows]

    owner = Dispatcher.from_database(sessions, active=1, waiting=0, clock=lambda: now)
    service = owner._service

    async def tick():
        nonlocal now
        tasks = await owner.dispatch_due()
        assert list(tasks) == [mid]
        result = await tasks[mid]
        now += timedelta(seconds=60)
        return result

    try:
        with patch("socket.getaddrinfo", return_value=[V4]) as dns:
            script = Script(monkeypatch, OK + b"\r\n")
            assert await tick() == "blocked"
            async with sessions() as session:
                admin = ApprovalService(session)
                await session.begin()
                assert not await admin.revoke(mid, 1)
                assert await admin.approve(mid, 1)
                await session.rollback()
            async with sessions.begin() as session:
                assert await approved_url(session, mid, 1) is None
                admin = ApprovalService(session)
                assert await admin.approve(mid, 1)
                assert not await admin.approve(mid, 1)
                assert await approved_url(session, mid, 1) == URL
                grant = await session.get(DestinationApproval, (mid, 1))
                assert grant.approved_at.tzinfo and grant.revoked_at is None

            async with sessions() as session:
                await session.begin()
                assert await ApprovalService(session).revoke(mid, 1)
                await session.rollback()
            async with sessions.begin() as session:
                assert await approved_url(session, mid, 1) == URL
                admin = ApprovalService(session)
                assert await admin.revoke(mid, 1)
                assert not await admin.revoke(mid, 1)
                grant = await session.get(DestinationApproval, (mid, 1))
                assert grant.revoked_at >= grant.approved_at
            assert await tick() == "blocked"
            assert await approve()
            assert not script.opens and not dns.called

            # The approval read must finish before the deadline milestone.
            job = await service._claim(mid)
            real_lookup = service.approval
            with monkeypatch.context() as clock:
                async def expire(*args):
                    assert await real_lookup(*args) == URL
                    deadline = current_check_deadline()
                    clock.setattr(asyncio.get_running_loop(), "time", lambda: deadline)
                    return URL

                clock.setattr(service, "approval", expire)
                observation = await service._exchange(job)
            assert observation == "missed" and not script.opens and not dns.called
            assert await service._record(job, observation) == "missed"
            now += timedelta(seconds=60)

            # A real engine failure waits behind a revocation at final recording.
            script = Script(monkeypatch, b"HTTP/1.1 503 Busy\r\n\r\n")
            job = await service._claim(mid)
            failure = await service._exchange(job)
            assert failure.http_status == 503 and script.closes == 1
            async with sessions() as writer:
                await writer.begin()
                assert await ApprovalService(writer).revoke(mid, 1)
                assert await behind_writer(writer, service._record(job, failure)) == "blocked"
            current, rows = await state()
            assert rows == ["blocked", "blocked", "missed", "blocked"]
            assert current.status == "up" and current.consecutive_failures == 2
            assert current.last_valid_check_at is None
            print("Missing, revoked, deadline and waiting recorder preserved streak two and no incident.")

            assert await approve()
            now += timedelta(seconds=60)
            job = await service._claim(mid)
            script = Script(monkeypatch, b"HTTP/1.1 503 Busy\r\n\r\n")
            failure = await service._exchange(job)
            assert failure.http_status == 503 and script.closes == 1
            original = IncidentRepository.add

            async def abort(repo, row):
                await original(repo, row)
                raise RuntimeError("rollback after insert")

            with patch.object(IncidentRepository, "add", abort):
                with pytest.raises(RuntimeError, match="rollback after insert"):
                    await service._record(job, failure)
            current, after = await state()
            assert rows == after and current.status == "up" and current.consecutive_failures == 2
            assert current.last_valid_check_at is None

            # Current-state semantics allow a fresh grant before final validation.
            now += timedelta(seconds=60)
            job = await service._claim(mid)
            script = Script(monkeypatch, OK + b"\r\n")
            success = await service._exchange(job)
            async with sessions.begin() as session:
                assert await ApprovalService(session).revoke(mid, 1)
            assert await approve()
            assert await service._record(job, success) == "success"
            assert dns.call_count == 3 and script.closes == 1
            assert str(script.opens[0][1]) == V4[4][0]
            assert b"Host: monitor.example.invalid:8443\r\n" in script.writes[0]
            current, _ = await state()
            assert current.consecutive_failures == 0 and current.last_valid_check_at == now
            print("Approval and revocation rollback, incident insert rollback, same-version regrant passed.")

        async with sessions() as writer:
            await MonitorService(writer).change_url(mid, URL + "/other")
            with pytest.raises(ValueError, match="stale"):
                await behind_writer(writer, approve())
        async with sessions.begin() as session:
            assert await approved_url(session, mid, 1) is None
            assert await approved_url(session, mid, 2) is None
            await MonitorService(session).change_url(mid, URL)
            assert await approved_url(session, mid, 3) is None
            with pytest.raises(ValueError, match="stale"):
                await ApprovalService(session).revoke(mid, 1)
            assert await ApprovalService(session).approve(mid, 3)
            assert await approved_url(session, mid, 3) == URL
            assert await approved_url(session, mid, 1) is None

        async with sessions.begin() as session:
            other = await MonitorService(session).create("other", URL + "/different")
            for key, version, url, reason in [
                (mid, 3, URL, "23505"), (mid, 2, URL, "23503"),
                (other.id, 1, URL, "23503"), (mid, 4, URL, "23503"),
            ]:
                with pytest.raises(IntegrityError) as error:
                    async with session.begin_nested():
                        session.add(DestinationApproval(
                            monitor_id=key, url_version=version, url_snapshot=url, approved_at=now,
                        ))
                        await session.flush()
                assert error.value.orig.sqlstate == reason
            for lifecycle in ("paused", "archived"):
                target = await MonitorRepository(session).get_for_update(mid)
                target.lifecycle = lifecycle
                await session.flush()
                assert await approved_url(session, mid, 3) is None
                with pytest.raises(ValueError, match="cannot be approved"):
                    await ApprovalService(session).approve(mid, 3)
            assert await ApprovalService(session).revoke(mid, 3)
        print("Stale writer, A-B-A, inactive, uniqueness and composite FK checks passed.")
    finally:
        await owner.aclose()
