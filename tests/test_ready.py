import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient

from backend.app import main
from backend.app.services.dispatcher import Dispatcher
from test_adapters import loop, run


def test_missing_resources():
    with TestClient(main.app) as client:
        assert client.get("/health/ready").status_code == 503
        assert client.get("/health/live").json() == {"status": "ok"}
    assert TestClient(main.app).get("/health/ready").status_code == 503


@pytest.mark.parametrize("case", ["disabled", "enabled", "error", "timeout", "cancel", "terminated"])
def test_readiness(case, run, monkeypatch, capsys):
    monkeypatch.setenv("SERVICEWATCH_DATABASE_URL", "postgresql://127.0.0.1/synthetic")
    enabled = case in ("enabled", "terminated")
    monkeypatch.setenv("SERVICEWATCH_MONITORING_ENABLED", str(enabled))
    probe = AsyncMock()
    entered = asyncio.Event()

    async def scalar(statement):
        assert str(statement) == "SELECT 1"
        if case == "error":
            raise OSError("private-marker")
        if case in ("timeout", "cancel"):
            entered.set()
            await asyncio.Future()
        return 1

    probe.__aenter__.return_value.scalar.side_effect = scalar
    dispatch = AsyncMock(return_value={})
    if case == "terminated":
        dispatch.side_effect = AssertionError("private-marker")
    monkeypatch.setattr(Dispatcher, "dispatch_due", dispatch)
    if case == "timeout":
        monkeypatch.setattr(main, "_PROBE_SECONDS", 0.0)

    async def check():
        async with main.lifespan(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url="http://localhost",
        ) as client:
            state = main.app.state
            factory = Mock(return_value=probe, kw=state.database_session_factory.kw)
            state.database_session_factory = factory
            worker = state.monitoring_worker
            if case == "terminated":
                await worker._task
            assert (await client.get("/health/live")).json() == {"status": "ok"}
            factory.assert_not_called()
            task = asyncio.create_task(client.get("/health/ready"))
            if case == "cancel":
                await entered.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                result = await task
                ready = case in ("enabled", "disabled")
                assert result.status_code == (200 if ready else 503)
                assert result.json() == {"status": "ready" if ready else "unavailable"}
            if case == "terminated":
                factory.assert_not_called()
            else:
                probe.__aexit__.assert_awaited_once()
            assert worker is state.monitoring_worker
            assert dispatch.await_count == int(enabled)

    if case == "terminated":
        with pytest.raises(RuntimeError, match="Monitoring loop failed"):
            run(asyncio.wait_for(check(), 5))
    else:
        run(asyncio.wait_for(check(), 5))
    assert "private-marker" not in capsys.readouterr().err
