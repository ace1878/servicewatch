"""Authenticated ASGI calls against the disposable worker database."""

import asyncio
from datetime import UTC, datetime, timedelta
from secrets import token_hex
from unittest.mock import patch

import pytest
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.app.main import app, lifespan
from backend.app.models import CheckResult, Incident, Monitor
from backend.app.repositories.approvals import ApprovalRepository
from backend.app.services.dispatcher import Dispatcher
from backend.app.services.monitors import MonitorService
from backend.app.services.worker import MonitoringWorker
from api_scenarios import ROOT
from approval_scenarios import behind_writer
from test_http_transport import OK, Script
from test_resolver import URL, V4


async def verify_admin(engine, monkeypatch):
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    token = token_hex(32)
    monkeypatch.setenv("SERVICEWATCH_ADMIN_TOKEN", token)
    monkeypatch.delenv("SERVICEWATCH_DATABASE_URL", raising=False)
    now = datetime(2005, 1, 1, tzinfo=UTC)

    async def cycle():
        nonlocal now
        owner = Dispatcher.from_database(sessions, clock=lambda: now)
        worker = MonitoringWorker(sessions, 5)
        done = asyncio.Event()

        async def delay():
            done.set()
            await worker._stop.wait()

        with patch.object(Dispatcher, "from_database", return_value=owner), patch.object(worker, "_poll_delay", delay):
            await worker.start()
            try:
                await done.wait()
            finally:
                await worker.aclose()
        now += timedelta(seconds=60)
        assert engine.pool.checkedout() == 0

    script = Script(monkeypatch, OK + b"\r\n")
    async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
        app.state.database_session_factory = sessions
        create = {"name": "admin", "url": URL}
        assert (await client.post(ROOT, json=create)).status_code == 401
        async with sessions() as session:
            assert await session.scalar(select(Monitor.id).where(Monitor.name == "admin")) is None
        client.headers["Authorization"] = "Bearer " + token
        response = await client.post(ROOT, json=create)
        assert response.status_code == 201
        mid = response.json()["id"]
        path = f"{ROOT}/{mid}"

        async def put(action, code=200, **body):
            response = await client.put(path + "/" + action, json=body)
            assert response.status_code == code and "private" not in response.text
            return response.json()

        async def grant(value, version=1, code=200):
            return await put("approval", code, approved=value, url_version=version)

        async def state():
            return (await client.get(path + "/approval")).json()

        assert (await client.put(ROOT + "/9223372036854775807/approval",
                                 json={"url_version": 1, "approved": True})).status_code == 404
        assert not (await state())["approved"]
        assert (await put("configuration", name="updated", interval_seconds=60))["config_generation"] == 2
        async with sessions.begin() as session:
            row = await session.get(Monitor, mid)
            row.next_check_at = now

        with patch("socket.getaddrinfo", return_value=[V4]) as dns:
            await cycle()
            assert (await grant(True)) == (await grant(True)) == {
                "approved": True, "effective": True, "url_version": 1,
            }
            assert not dns.called and not script.opens
            await cycle()
            assert (await grant(False)) == (await grant(False))
            await cycle()
            assert (await grant(True))["effective"]
            # Hold a URL mutation until the API writer demonstrably blocks on the same monitor.
            async with sessions() as writer:
                await writer.begin()
                await MonitorService(writer, clock=lambda: now).change_url(mid, URL + "/other")
                await behind_writer(writer, grant(True, code=409))
            assert (await state()) == {"url_version": 2, "approved": False, "effective": False}
            await cycle()
            assert dns.call_count == script.closes == len(script.opens) == 1
            assert (await put("url", url=URL))["url_version"] == 3
            assert not (await state())["approved"]
            history = (await client.get(path + "/url-versions")).json()["items"]
            assert [row["url"] for row in history] == [URL, URL + "/other", URL]
            await grant(True, 1, 409)
            await grant(True, 3)
            await put("lifecycle", lifecycle="paused")
            assert (await state()) == {"url_version": 3, "approved": True, "effective": False}
            await grant(True, 3, 409)
            await put("lifecycle", lifecycle="active")
            assert (await state())["effective"]
            assert dns.call_count == 1

        save = ApprovalRepository.save
        flushed = asyncio.Event()

        async def abort(repo, row):
            await save(repo, row)
            flushed.set()
            await asyncio.Future()

        with patch.object(ApprovalRepository, "save", abort):
            task = asyncio.create_task(grant(False, 3))
            try:
                await flushed.wait()
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert (await state())["effective"]

        async def fail(repo, row):
            await save(repo, row)
            raise SQLAlchemyError("private")

        with patch.object(ApprovalRepository, "save", fail):
            await grant(False, 3, 503)
        assert (await state())["effective"]
        await put("lifecycle", lifecycle="archived")
        await put("lifecycle", 409, lifecycle="active")
        await put("url", 409, url=URL)
        await grant(True, 3, 409)
        assert not (await grant(False, 3))["approved"]
        async with sessions() as session:
            row = await session.get(Monitor, mid)
            assert row.lifecycle == "archived" and row.next_check_at is None
            assert not row.consecutive_failures and row.status == "unknown"
            assert await session.scalar(select(Incident).where(Incident.monitor_id == mid)) is None
            rows = await session.scalars(select(CheckResult.result).where(
                CheckResult.monitor_id == mid,
            ).order_by(CheckResult.scheduled_at))
            assert list(rows) == ["blocked", "success", "blocked", "blocked"]
    assert engine.pool.checkedout() == 0
    print("Admin API worker, locked stale version, A-B-A, lifecycle and two flushed rollbacks passed.")
