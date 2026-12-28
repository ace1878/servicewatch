"""No public DNS, network or database. Use the existing guarded Selector loop."""

import asyncio
import threading
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError

from backend.app import main
from backend.app.checks import adapters, http_transport
from backend.app.config import Settings
from backend.app.repositories.check_results import CheckResultRepository
from backend.app.services.approvals import approved_url
from backend.app.services.dispatcher import Dispatcher
from backend.app.services.worker import MonitoringWorker
from test_adapters import loop, run
from test_dispatcher import memory
from test_http_transport import OK, Script
from test_resolver import V4, dns


@pytest.mark.parametrize("bad", [0, -1, True, False, float("nan"), float("inf"), 301, 0.01])
def test_interval(bad, run):
    with pytest.raises(ValidationError):
        Settings(monitoring_poll_seconds=bad)

    async def check():
        with pytest.raises(ValueError):
            MonitoringWorker(None, bad)
    run(check())


def install(monkeypatch, dispatcher):
    factory = Mock(return_value=dispatcher)
    monkeypatch.setattr(Dispatcher, "from_database", factory)
    return factory


def test_fixed_delay_and_recovery(loop, run, monkeypatch, caplog):
    slow = asyncio.Event()
    now = [100.0]
    monkeypatch.setattr(loop, "time", lambda: now[0])
    owner = AsyncMock()
    calls = []
    gate = asyncio.Event()

    async def discover():
        calls.append(now[0])
        if len(calls) <= 2:
            raise OperationalError("secret", {}, Exception("private"))
        if len(calls) == 3:
            slow.set()
            return {1: asyncio.create_task(gate.wait())}
        return {}

    owner.dispatch_due.side_effect = discover
    factory = install(monkeypatch, owner)

    async def scenario():
        worker = MonitoringWorker(None, 5)
        polling = asyncio.Queue()
        delay = worker._poll_delay

        async def observe():
            polling.put_nowait(now[0])
            await delay()

        worker._poll_delay = observe
        starts = await asyncio.gather(worker.start(), worker.start(), return_exceptions=True)
        assert starts[0] is None and isinstance(starts[1], RuntimeError)
        assert await polling.get() == 100
        now[0] = 105
        assert await polling.get() == 105
        now[0] = 110
        await slow.wait()
        now[0] = 200
        await asyncio.sleep(0)
        assert calls == [100, 105, 110]
        gate.set()
        assert await polling.get() == 200
        now[0] = 205
        assert await polling.get() == 205
        await asyncio.gather(worker.aclose(), worker.aclose())
        assert calls == [100, 105, 110, 205]
        with pytest.raises(RuntimeError):
            await worker.start()
        factory.assert_called_once()
        owner.retire.assert_awaited_once()
    run(scenario())
    assert caplog.text.count("discovery unavailable") == 2
    assert "private" not in caplog.text and "secret" not in caplog.text


def test_terminal_error_observed(run, monkeypatch, caplog):
    owner = AsyncMock()
    owner.dispatch_due.side_effect = AssertionError("secret")
    install(monkeypatch, owner)

    async def scenario():
        worker = MonitoringWorker(None, 1)
        await worker.start()
        await worker._stop.wait()
        with pytest.raises(RuntimeError, match="loop failed"):
            await worker.aclose()
        assert worker.released
        owner.retire.assert_awaited_once()
    run(asyncio.wait_for(scenario(), 5))
    assert "will not restart" in caplog.text and "secret" not in caplog.text


def test_immediate_shutdown_and_loop_affinity(run, monkeypatch):
    owner = AsyncMock()
    install(monkeypatch, owner)

    async def scenario():
        worker = MonitoringWorker(None, 1)
        await worker.start()
        await worker.aclose()
        owner.dispatch_due.assert_not_awaited()
        other = MonitoringWorker(None, 1)
        await other.aclose()
        with pytest.raises(RuntimeError):
            await other.start()
        return worker

    worker = run(scenario())
    for op in (worker.start, worker.aclose):
        with pytest.raises(RuntimeError, match="Wrong"):
            asyncio.run(op())


@pytest.mark.parametrize("phase", ["approval", "network", "persistence", "internal"])
def test_admitted_check_exit(phase, memory, dns, monkeypatch, run, caplog):
    async def scenario():
        owner = memory.dispatcher()
        install(monkeypatch, owner)
        stream = Script(monkeypatch, OK + b"\r\n")
        entered = asyncio.Event()

        async def block(*args):
            entered.set()
            if phase == "internal":
                raise AssertionError("private")
            await asyncio.Future()

        if phase in ("approval", "internal"):
            owner._service.approval = block
        elif phase == "network":
            stream.read = block
        else:
            monkeypatch.setattr(CheckResultRepository, "add", block)
        worker = MonitoringWorker(memory, 1)
        await worker.start()
        try:
            await entered.wait()
            if phase != "internal":
                task, = owner._tasks.values()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        finally:
            await worker.aclose()
        assert worker.released and not owner._tasks and not memory.sessions
        assert not memory.rows and memory.monitors[1].consecutive_failures == 0
        assert stream.closes == int(phase in ("network", "persistence"))
    run(asyncio.wait_for(scenario(), 6))
    assert "private" not in caplog.text
    if phase == "internal":
        assert "failed internally" in caplog.text


@pytest.mark.parametrize("kind", ["dns", "tls"])
def test_drain_detached_native_work(kind, memory, dns, loop, run, monkeypatch):
    gate = threading.Event()
    entered = asyncio.Event()

    def block(*args):
        loop.call_soon_threadsafe(entered.set)
        assert gate.wait(8)
        return [V4] if kind == "dns" else object()

    async def scenario():
        owner = memory.dispatcher()
        install(monkeypatch, owner)
        if kind == "dns":
            dns.side_effect = block
        else:
            async def opening(*args, deadline):
                await adapters.tls_admission.get().load(deadline)
                raise AssertionError
            monkeypatch.setattr(adapters, "_client_context", block)
            monkeypatch.setattr(http_transport, "open_stream", opening)
        worker = MonitoringWorker(memory, 1)
        await worker.start()
        try:
            await entered.wait()
            task, = owner._tasks.values()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            close = asyncio.create_task(worker.aclose())
            await worker._stop.wait()
            close.cancel()
            await asyncio.sleep(0)
            assert not close.done() and not worker.released
            assert owner._service.resolver._pending if kind == "dns" else owner._tls._pending
            with pytest.raises(RuntimeError):
                await worker.start()
        finally:
            gate.set()
            await worker.aclose()
        with pytest.raises(asyncio.CancelledError):
            await close
        assert not owner._tls._pending and not owner._service.resolver._pending
        assert not memory.rows and not memory.sessions
        assert not any(t.name.startswith("servicewatch-dns") for t in threading.enumerate())
    run(asyncio.wait_for(scenario(), 7))


def test_shutdown_warning_is_not_completion(loop, run, monkeypatch, caplog):
    owner = AsyncMock()
    entered, finish = asyncio.Event(), asyncio.Event()
    owner.dispatch_due.return_value = {}
    timers = []
    schedule = loop.call_later

    def record(seconds, callback, *args, **kwargs):
        if seconds == 30:
            timers.append((callback, args))
        return schedule(seconds, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", record)

    async def retire():
        entered.set()
        await finish.wait()

    owner.retire.side_effect = retire
    install(monkeypatch, owner)

    async def scenario():
        worker = MonitoringWorker(None, 1)
        await worker.start()
        close = asyncio.create_task(worker.aclose())
        await entered.wait()
        (callback, args), = timers
        callback(*args)
        assert "still pending" in caplog.text and not close.done() and not worker.released
        finish.set()
        await close
        assert worker.released
    run(scenario())


def test_failed_retirement_blocks_lifespan_replacement(run, monkeypatch):
    monkeypatch.setenv("SERVICEWATCH_DATABASE_URL", "postgresql://localhost/synthetic")
    monkeypatch.setenv("SERVICEWATCH_MONITORING_ENABLED", "true")
    owner = AsyncMock()
    owner.retire.side_effect = RuntimeError("private")
    factory = install(monkeypatch, owner)

    async def scenario():
        app = FastAPI()
        with pytest.raises(RuntimeError, match="shutdown incomplete") as error:
            async with main.lifespan(app):
                pass
        assert error.value.__context__ is None
        with pytest.raises(RuntimeError, match="already active"):
            async with main.lifespan(app):
                pytest.fail("replacement started")
        factory.assert_called_once()
        assert not app.state.incomplete_worker.released
        await app.state.database_session_factory.kw["bind"].dispose()
    run(scenario())


def test_lifespan_default_and_missing_database(run, monkeypatch):
    factory = install(monkeypatch, None)

    async def scenario():
        app = FastAPI()
        async with main.lifespan(app):
            assert not app.state.settings.monitoring_enabled
        monkeypatch.setenv("SERVICEWATCH_MONITORING_ENABLED", "true")
        with pytest.raises(ValueError, match="database"):
            async with main.lifespan(app):
                pytest.fail("missing database")
        assert not hasattr(app.state, "settings")
        factory.assert_not_called()
    run(scenario())


@pytest.mark.parametrize("fail_start", [False, True])
def test_lifespan_order(fail_start, loop, run, monkeypatch):
    monkeypatch.setenv("SERVICEWATCH_DATABASE_URL", "postgresql://localhost/synthetic")
    monkeypatch.setenv("SERVICEWATCH_MONITORING_ENABLED", "true")
    monkeypatch.setenv("SERVICEWATCH_MONITORING_POLL_SECONDS", "2.5")
    events = []
    entered, release = asyncio.Event(), asyncio.Event()
    app = FastAPI()
    create = loop.create_task

    def schedule(coro, **kwargs):
        if fail_start and kwargs.get("name") == "monitoring":
            raise RuntimeError("injected")
        return create(coro, **kwargs)

    async def dispatch(owner):
        assert owner._service.approval is approved_url
        assert owner._service.sessions is app.state.database_session_factory
        events.append("dispatch")
        entered.set()
        await release.wait()
        return {}

    retire = Dispatcher.retire

    async def retiring(owner):
        await retire(owner)
        events.append("retired")

    async def dispose(engine):
        events.append("dispose")
        await engine.dispose()

    monkeypatch.setattr(loop, "create_task", schedule)
    monkeypatch.setattr(Dispatcher, "dispatch_due", dispatch)
    monkeypatch.setattr(Dispatcher, "retire", retiring)
    monkeypatch.setattr(main, "dispose_database_engine", dispose)

    async def serve():
        async with main.lifespan(app):
            assert app.state.settings.monitoring_poll_seconds == 2.5
            await entered.wait()

    async def scenario():
        if fail_start:
            with pytest.raises(RuntimeError, match="injected"):
                await serve()
            assert events == ["retired", "dispose"]
        else:
            serving = asyncio.create_task(serve())
            try:
                await entered.wait()
                await asyncio.sleep(0)
                with pytest.raises(RuntimeError, match="already active"):
                    await serve()
                assert events == ["dispatch"]
            finally:
                release.set()
                await serving
            assert events == ["dispatch", "retired", "dispose"]
        assert not hasattr(app.state, "settings")
    run(asyncio.wait_for(scenario(), 6))
