import asyncio
import sys
from unittest.mock import call, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from uvicorn import Config

from backend.app import main
from backend.app.database import DatabaseSession


DATABASE_URL = "postgresql://fixture-user:fixture-password@db.example.invalid/servicewatch"


@pytest.fixture
def database_app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setenv("SERVICEWATCH_DATABASE_URL", DATABASE_URL)
    return FastAPI(lifespan=main.lifespan)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Uvicorn loop factory")
def test_uvicorn_uses_windows_selector_loop() -> None:
    factory = Config("backend.app.main:app", loop="backend.app.main:create_server_loop").get_loop_factory()
    assert factory is not None
    loop = factory()
    try:
        assert isinstance(loop, asyncio.SelectorEventLoop)
    finally:
        loop.close()


def test_loop_factory_defers_to_native_factory_on_other_platforms(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    with patch.object(asyncio, "new_event_loop") as native_loop:
        assert main.create_server_loop() is native_loop.return_value
        native_loop.assert_called_once_with()


def test_database_dependency_is_optional(
    database_app: FastAPI, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SERVICEWATCH_DATABASE_URL")

    @database_app.get("/database")
    async def database_route(session: DatabaseSession) -> dict[str, bool]:
        return {"available": True}

    with patch.object(main, "create_database_engine") as create_engine, TestClient(database_app) as client:
        response = client.get("/database")
        assert response.status_code == 503
        assert response.json() == {"detail": "Database is not configured."}
        create_engine.assert_not_called()
    assert not hasattr(database_app.state, "database_session_factory")


def test_requests_get_independent_sessions_closed_before_return(database_app: FastAPI) -> None:
    received: list[AsyncSession] = []

    @database_app.get("/database")
    async def database_route(session: DatabaseSession) -> dict[str, bool]:
        received.append(session)
        return {"ok": True}

    with (
        patch.object(AsyncSession, "close", autospec=True) as close,
        patch.object(AsyncSession, "commit", autospec=True) as commit,
        TestClient(database_app) as client,
    ):
        factory = database_app.state.database_session_factory
        engine = factory.kw["bind"]
        assert isinstance(engine, AsyncEngine)
        original_pool = engine.pool
        for index in range(2):
            assert client.get("/database").json() == {"ok": True}
            assert close.await_count == index + 1
        assert received[0] is not received[1]
        close.assert_has_awaits([call(session) for session in received])
        commit.assert_not_awaited()
    assert engine.pool is not original_pool
    assert not hasattr(database_app.state, "database_session_factory")


def test_request_failure_closes_session(database_app: FastAPI) -> None:
    original_error = RuntimeError("Application error")
    received: list[AsyncSession] = []

    @database_app.get("/database")
    async def database_route(session: DatabaseSession) -> None:
        received.append(session)
        raise original_error

    with patch.object(AsyncSession, "close", autospec=True) as close, TestClient(database_app) as client:
        with pytest.raises(RuntimeError, match="Application error") as caught:
            client.get("/database")
        assert caught.value is original_error
        close.assert_awaited_once_with(received[0])


def test_database_error_does_not_expose_credentials(
    database_app: FastAPI, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
) -> None:
    @database_app.get("/database")
    async def database_route(session: DatabaseSession) -> None:
        raise OperationalError(None, None, RuntimeError(DATABASE_URL))

    with TestClient(database_app) as client:
        response = client.get("/database")
    assert response.status_code == 503
    assert response.json() == {"detail": "Database operation failed."}
    captured = capsys.readouterr()
    outputs = (response.text, captured.out, captured.err, caplog.text)
    assert all(secret not in output for output in outputs for secret in (DATABASE_URL, "fixture-user", "fixture-password"))


def test_lifespan_disposes_engine_on_exception(database_app: FastAPI) -> None:
    async def check() -> None:
        with pytest.raises(RuntimeError, match="Lifespan error"):
            async with main.lifespan(database_app):
                engine = database_app.state.database_session_factory.kw["bind"]
                original_pool = engine.pool
                raise RuntimeError("Lifespan error")
        assert engine.pool is not original_pool
        assert not hasattr(database_app.state, "database_session_factory")

    asyncio.run(check())


def test_disposal_failure_does_not_expose_credentials(database_app: FastAPI) -> None:
    with patch.object(AsyncEngine, "dispose", side_effect=OperationalError(None, None, RuntimeError(DATABASE_URL))):
        with pytest.raises(RuntimeError, match="Database engine disposal failed") as caught:
            with TestClient(database_app):
                pass
    assert caught.value.__context__ is None
    assert DATABASE_URL not in str(caught.value)
    assert not hasattr(database_app.state, "database_session_factory")
