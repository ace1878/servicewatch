"""Run a real application lifespan in the freshly migrated disposable database."""

import asyncio
from datetime import UTC, datetime, timedelta
from secrets import token_hex
from unittest.mock import patch

from httpx2 import ASGITransport, AsyncClient

from backend.app.main import app, lifespan
from backend.app.services.dispatcher import Dispatcher
from backend.app.services.worker import MonitoringWorker
from api_scenarios import ROOT
from test_http_transport import OK, Script
from test_resolver import URL, V4


async def verify_lifecycle(isolated, monkeypatch):
    now = datetime(2035, 1, 1, tzinfo=UTC)
    idle, advance = asyncio.Event(), asyncio.Event()
    original = Dispatcher.from_database
    initial_tasks = asyncio.all_tasks()
    exiting = False
    token = token_hex(32)
    success, failure = OK + b"\r\n", b"HTTP/1.1 503 Busy\r\n\r\n"

    async def delay(worker):
        idle.set()
        if exiting:
            await worker._stop.wait()
            return
        await advance.wait()
        advance.clear()

    async def tick():
        nonlocal now
        now += timedelta(seconds=60)
        idle.clear()
        advance.set()
        await idle.wait()

    async def request(method, path, **body):
        result = await client.request(method, path, **({"json": body} if body else {}))
        assert result.status_code == (201 if method == "POST" else 200)
        return result.json()

    with monkeypatch.context() as env, patch("socket.getaddrinfo", return_value=[V4]) as dns:
        env.setenv("SERVICEWATCH_ENV", "test")
        env.setenv("SERVICEWATCH_DATABASE_URL", isolated._replace(
            query="hostaddr=127.0.0.1&connect_timeout=5",
        ).geturl())
        env.setenv("SERVICEWATCH_ADMIN_TOKEN", token)
        env.setenv("SERVICEWATCH_MONITORING_ENABLED", "true")
        env.setattr(Dispatcher, "from_database", staticmethod(lambda sessions: original(sessions, clock=lambda: now)))
        env.setattr(MonitoringWorker, "_poll_delay", delay)
        script = Script(env, success, failure, failure, failure, success, success)
        async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            worker = app.state.monitoring_worker
            pool = app.state.database_session_factory.kw["bind"].pool
            try:
                await idle.wait()
                assert await request("GET", "/health/live") == {"status": "ok"}
                assert await request("GET", "/health/ready") == {"status": "ready"}
                client.headers["Authorization"] = "Bearer " + token
                monitor = await request("POST", ROOT, name="lifecycle", url=URL)
                path = f"{ROOT}/{monitor['id']}"
                assert not (await request("GET", path + "/approval"))["approved"]
                await tick()
                assert not dns.called and not script.opens
                await request("PUT", path + "/approval", url_version=1, approved=True)
                for index, status in enumerate(("up", "up", "up", "down", "down", "up")):
                    await tick()
                    row = await request("GET", path)
                    assert row["status"] == status and row["last_valid_check_at"]
                    incidents = (await request("GET", path + "/incidents"))["items"]
                    if index < 3:
                        assert not incidents
                    else:
                        incident, = incidents
                        assert bool(incident["closed_at"]) == (index == 5)
                assert incident["closure_reason"] == "recovered"
                history = (await request("GET", path + "/check-results"))["items"]
                assert [r["result"] for r in reversed(history)] == [
                    "blocked", "success", "failure", "failure", "failure", "success", "success",
                ]
                assert all(0 <= r["response_time_ms"] <= r["elapsed_ms"] for r in history[:-1])
                for state in ("paused", "active"):
                    row = await request("PUT", path + "/lifecycle", lifecycle=state)
                    assert row["lifecycle"] == state
                    if state == "paused":
                        await tick()
                        assert row["next_check_at"] is None
                await request("PUT", path + "/url", url=URL + "/new")
                assert await request("GET", path + "/approval") == {
                    "url_version": 2, "approved": False, "effective": False,
                }
                await tick()
                row = await request("PUT", path + "/lifecycle", lifecycle="archived")
                assert row["next_check_at"] is None and row["lifecycle"] == "archived"
                await tick()
                final = (await request("GET", path + "/check-results"))["items"]
                assert final[1:] == history and final[0]["result"] == "blocked" and final[0]["url_version"] == 2
                assert dns.call_count == len(script.opens) == script.closes == 6
                assert pool.checkedout() == 0
            finally:
                exiting = True
                advance.set()
    assert worker.released and not worker.running and not pool.checkedout()
    assert not (asyncio.all_tasks() - initial_tasks)
    print("Lifespan ready, blocked, success, three failures, two recoveries, pause/resume, new version blocked, archive idle, pool empty.")
