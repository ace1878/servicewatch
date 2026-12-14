"""Checks run only inside the migration test's disposable PostgreSQL database."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from backend.app.models import CheckResult, Incident, Monitor, MonitorURLVersion
from backend.app.repositories.check_results import CheckResultRepository
from backend.app.repositories.incidents import IncidentRepository
from backend.app.repositories.monitors import MonitorRepository
from backend.app.services.monitors import MonitorService


START = datetime(2026, 1, 1, tzinfo=UTC)
CHANGE = START + timedelta(hours=1)
OLD = "https://old.invalid/"
NEW = "https://new.invalid/"


def result(mid, seconds=0, *, version=1, url=OLD, completed=START):
    return CheckResult(
        monitor_id=mid, url_version=version, url_snapshot=url, config_generation=version,
        scheduled_at=START + timedelta(seconds=seconds), completed_at=completed, result="missed",
    )


def incident(mid, opened=START):
    return Incident(monitor_id=mid, url_version=1, url_snapshot=OLD, opened_at=opened, cause="timeout")


async def snapshot(sessions):
    async with sessions() as session:
        return {
            model: (await session.execute(select(model.__table__).order_by(*model.__table__.primary_key))).all()
            for model in (Monitor, MonitorURLVersion, CheckResult, Incident)
        }


async def verify_monitor_operations(engine: AsyncEngine) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as session:
        settings = [await session.scalar(text("SHOW " + key))
                    for key in ("block_size", "server_encoding", "transaction_isolation")]
        print("block_size / server_encoding / isolation:", *settings)
        assert settings == ["8192", "UTF8", "read committed"]
        service = MonitorService(session)
        target = await service.create("Change", OLD)
        mid = target.id
        target.status, target.consecutive_failures = "down", 3
        target.last_valid_check_at = target.next_check_at = START
        paused = await service.create("Paused", OLD)
        paused.lifecycle, paused.next_check_at = "paused", START
        await service.monitors.add_url_version(mid, 4, NEW)
        checks, issues = CheckResultRepository(session), IncidentRepository(session)
        first = await checks.add(result(mid))
        second = await checks.add(result(mid, 1))
        await checks.add(result(paused.id))
        closed = await issues.add(incident(mid))
        await issues.close(closed.id, START, "recovered")
        opened = await issues.add(incident(mid))
        await issues.add(incident(paused.id))

    async with sessions() as session:
        await MonitorRepository(session).get_for_update(mid)
        check_id = (await CheckResultRepository(session).add(result(mid, 2))).id
        row = incident(mid)
        row.closed_at, row.closure_reason = START, "monitor_archived"
        issue_id = (await IncidentRepository(session).add(row)).id
        await session.rollback()
    async with sessions.begin() as session:
        await MonitorRepository(session).get_for_update(mid)
        for repo, existing, absent in (
            (CheckResultRepository(session), first, check_id),
            (IncidentRepository(session), opened, issue_id),
        ):
            assert (await repo.get_by_id(existing.id)).monitor_id == mid
            assert await repo.get_by_id(absent) is None
        checks, issues = CheckResultRepository(session), IncidentRepository(session)
        assert (await checks.get_by_schedule(mid, 1, START)).id == first.id
        assert await checks.get_by_schedule(mid, 2, START) is None
        assert (await issues.get_open_for_monitor(mid)).id == opened.id
        with pytest.raises(ValueError):
            await issues.close(closed.id, CHANGE, "url_changed")
        for repo, row, constraint in (
            (checks, result(mid), "uq_check_results_monitor_id_config_generation_scheduled_at"),
            (issues, incident(mid), "uq_incidents_open_monitor"),
            (checks, result(mid, 3, url=NEW), "fk_check_results_url"),
        ):
            with pytest.raises(IntegrityError) as caught:
                async with session.begin_nested():
                    await repo.add(row)
            error = caught.value.orig
            assert (error.sqlstate, error.diag.constraint_name) == (
                "23503" if constraint.startswith("fk_") else "23505", constraint,
            )
    print("Repositories: commit, rollback, ID/schedule lookup, duplicate and snapshot rejection verified.")

    before = await snapshot(sessions)
    async with sessions.begin() as session:
        await MonitorService(session).change_url(mid, OLD)
    assert await snapshot(sessions) == before
    async with sessions() as session:
        service = MonitorService(session, clock=lambda: CHANGE)
        close = service.incidents.close

        async def abort_after_close(*args):
            await close(*args)
            assert (await session.get(Monitor, mid)).url_version == 5
            assert (await session.get(Incident, opened.id)).closed_at == CHANGE
            raise RuntimeError("abort after flush")

        with patch.object(service.incidents, "close", abort_after_close):
            with pytest.raises(RuntimeError, match="abort after flush"):
                async with session.begin():
                    await service.change_url(mid, NEW)
    assert await snapshot(sessions) == before
    print("No-op and injected failure after all flushes: independent full snapshots unchanged.")

    async with sessions.begin() as session:
        service = MonitorService(session, clock=lambda: CHANGE)
        await service.change_url(mid, NEW)
        await service.change_url(paused.id, NEW)
    after = await snapshot(sessions)
    assert after[CheckResult] == before[CheckResult]
    assert set(before[MonitorURLVersion]) < set(after[MonitorURLVersion])
    assert [r for r in after[Incident] if r.id == closed.id] == [r for r in before[Incident] if r.id == closed.id]
    async with sessions.begin() as session:
        service = MonitorService(session)
        current = await service.get_by_id(mid)
        assert (current.url, current.url_version, current.config_generation) == (NEW, 5, 2)
        assert (current.lifecycle, current.status, current.next_check_at) == ("active", "unknown", CHANGE)
        assert (current.consecutive_failures, current.consecutive_successes, current.last_valid_check_at) == (0, 0, None)
        other = await service.get_by_id(paused.id)
        assert (other.lifecycle, other.next_check_at) == ("paused", None)
        issues = IncidentRepository(session)
        assert await issues.get_open_for_monitor(mid) is None
        old = await issues.get_by_id(opened.id)
        assert (old.closure_reason, old.closed_at) == ("url_changed", CHANGE)
        assert (old.monitor_id, old.opened_at, old.url_version, old.url_snapshot, old.cause) == (
            mid, START, 1, OLD, "timeout",
        )
        checks = CheckResultRepository(session)
        await service.monitors.get_for_update(mid)
        latest = await checks.add(result(mid, 4, version=5, url=NEW, completed=CHANGE))
        new_issue = await issues.add(Incident(
            monitor_id=mid, url_version=5, url_snapshot=NEW, opened_at=CHANGE, cause="tls_error",
        ))
        for repo, newest, tied in (
            (checks, latest, [second.id, first.id]), (issues, new_issue, [opened.id, closed.id]),
        ):
            async def ids(**kwargs):
                return [r.id for r in await repo.list_for_monitor(mid, **kwargs)]

            assert await ids() == [newest.id, *tied]
            assert await ids(start=START, end=CHANGE) == tied
            assert await ids(start=CHANGE) == [newest.id]
            assert await ids(url_version=1) == tied
            assert await ids(url_version=5, end=CHANGE) == []
            assert await ids(limit=1, offset=2) == tied[1:]
    print("Active and paused changes persisted. History, incident closure, versions and tied pages verified.")
    await verify_length(sessions, paused.id)
    await verify_race(sessions, mid, OLD, "https://third.invalid/", 7, 4)
    await verify_race(sessions, mid, OLD, OLD, 8, 5)
    final = await snapshot(sessions)
    assert set(before[CheckResult]) <= set(final[CheckResult])
    assert set(after[Incident]) <= set(final[Incident])
    assert set(after[MonitorURLVersion]) <= set(final[MonitorURLVersion])


async def verify_length(sessions, mid):
    async with sessions.begin() as session:
        repo = MonitorRepository(session)
        await repo.get_for_update(mid)
        for n, prefix in enumerate((OLD, OLD + "한" * 600), 20):
            edge = prefix + "x" * (2048 - len(prefix.encode()))
            assert len(edge.encode()) == 2048
            await repo.add_url_version(mid, n, edge)
            with pytest.raises(IntegrityError) as caught:
                async with session.begin_nested():
                    await session.execute(text("""
                        INSERT INTO monitor_url_versions (monitor_id, version, url) VALUES (:id, 99, :url)
                    """), {"id": mid, "url": edge + "x"})
            error = caught.value.orig
            assert (error.sqlstate, error.diag.constraint_name) == ("23514", "ck_monitor_url_versions_url_length")
            assert (await repo.get_url_version(mid, n)).url == edge
    print("ASCII and multibyte: 2048 bytes accepted, direct 2049-byte INSERT rejected (23514).")


async def verify_race(sessions, mid, first_url, second_url, version, generation):
    async with asyncio.timeout(10), sessions() as owner, sessions() as waiter:
        await owner.begin()
        await waiter.begin()
        for session in (owner, waiter):
            await session.execute(text("SET LOCAL lock_timeout = '4s'"))
        contender = MonitorService(waiter)
        cached = await contender.get_by_id(mid)
        pid = await waiter.scalar(text("SELECT pg_backend_pid()"))
        first = await MonitorService(owner).change_url(mid, first_url)
        assert first.url_version == cached.url_version + 1
        assert first.config_generation == cached.config_generation + 1
        ready = asyncio.Event()

        async def compete():
            ready.set()
            return await contender.change_url(mid, second_url)

        task = asyncio.create_task(compete())
        try:
            await ready.wait()
            blocked = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
            while not await owner.scalar(blocked, {"pid": pid}):
                assert not task.done()
            await owner.commit()
            second = await task
            assert second is cached and second.url == second_url
            await waiter.commit()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    async with sessions() as session:
        repo = MonitorRepository(session)
        stored = await repo.get_by_id(mid)
        assert (stored.url_version, stored.config_generation, stored.url) == (version, generation, second_url)
        assert [(v.version, v.url) for v in await repo.list_url_versions(mid) if v.version >= first.url_version] == (
            [(version, first_url)] if first_url == second_url else [(version - 1, first_url), (version, second_url)]
        )
    print(f"pg_blocking_pids confirmed serialization. Converged={first_url == second_url}, {version=}, {generation=}.")
