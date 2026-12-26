"""Exercise the actual engine with synthetic DNS and in-memory repository fixtures."""

import asyncio
import socket
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest

from backend.app.checks import adapters, connection, http_transport, secure_transport
from backend.app.checks.contracts import TransportFailure
from backend.app.checks.engine import current_check_deadline
from backend.app.models import Monitor
from backend.app.repositories.check_results import CheckResultRepository
from backend.app.repositories.incidents import IncidentRepository
from backend.app.repositories.monitors import MonitorRepository
from backend.app.security import destination
from backend.app.services.dispatcher import Dispatcher
from test_adapters import HOST, allow_listener, loop, run
from test_http_transport import INFO, OK, Script
from test_resolver import URL, V4, dns
from test_secure_transport import row
from test_streams import PIN, V13, contexts


NOW = datetime(2026, 1, 1, tzinfo=UTC)
PREVIOUS = datetime(2025, 12, 31, tzinfo=UTC)


class Memory:
    """Only sequential state or disjoint monitors. Real locking is tested on PostgreSQL."""

    def __init__(self, monkeypatch):
        self.monitors = {
            i: Monitor(id=i, url=URL, url_version=3, config_generation=7, lifecycle="active",
                       status="unknown", interval_seconds=60, created_at=NOW,
                       consecutive_failures=0, consecutive_successes=0)
            for i in range(1, 12)
        }
        self.rows = []
        self.sessions = 0
        self.approve = AsyncMock(return_value=URL)

        async def due(repo, now, exclude, limit):
            return [i for i, m in self.monitors.items()
                    if i not in exclude and (m.next_check_at or m.created_at) <= now][:limit]

        async def get(repo, key):
            return self.monitors[key]

        async def add(repo, result):
            self.rows.append(result)

        monkeypatch.setattr(MonitorRepository, "due_ids", due)
        monkeypatch.setattr(MonitorRepository, "get_for_update", get)
        monkeypatch.setattr(CheckResultRepository, "add", add)
        monkeypatch.setattr(CheckResultRepository, "get_by_schedule", AsyncMock(return_value=None))
        monkeypatch.setattr(CheckResultRepository, "latest_schedule", AsyncMock(return_value=None))
        monkeypatch.setattr(IncidentRepository, "get_open_for_monitor", AsyncMock(return_value=None))

    @asynccontextmanager
    async def begin(self):
        self.sessions += 1
        try:
            yield self
        finally:
            self.sessions -= 1

    __call__ = begin

    def dispatcher(self, active=1, waiting=0):
        return Dispatcher(self, self.approve, active=active, waiting=waiting, clock=lambda: NOW)


@pytest.fixture
def memory(monkeypatch):
    return Memory(monkeypatch)


async def single(dispatcher):
    tasks = await dispatcher.dispatch_due()
    assert len(tasks) == 1
    return next(iter(tasks.values()))


@pytest.mark.parametrize("reason", [
    None, "http_status", "dns_error", "connection_error", "tls_error", "timeout", "header_limit",
])
def test_outcomes(run, memory, dns, monkeypatch, reason):
    async def scenario():
        owner = memory.dispatcher()
        script = Script(monkeypatch, b"HTTP/1.1 503 Busy\r\n\r\n" if reason else OK + b"\r\n")
        if reason == "dns_error":
            dns.side_effect = socket.gaierror()
        elif reason and reason != "http_status":
            monkeypatch.setattr(http_transport, "open_stream", AsyncMock(side_effect=TransportFailure(reason)))
        try:
            task = await single(owner)
            assert await task == ("success" if not reason else "failure")
            record, = memory.rows
            assert (record.monitor_id, record.url_version, record.config_generation) == (1, 3, 7)
            assert record.failure_reason == reason and record.scheduled_at == NOW
            assert dns.call_count == 1 and memory.approve.await_count == 2
            assert all(call.args == (memory, 1, 3) for call in memory.approve.await_args_list)
            if reason in (None, "http_status"):
                assert len(script.writes) == script.closes == 1
                assert record.http_status == (503 if reason else 200)
            else:
                assert record.response_time_ms is record.http_status is None
        finally:
            await owner.aclose()
        assert memory.sessions == 0

    run(scenario())


@pytest.mark.parametrize("case", ["missing", "different", "mixed", "invalid", "blank", "revoked", "internal"])
def test_no_outage(run, memory, dns, monkeypatch, case):
    async def scenario():
        owner = memory.dispatcher()
        monitor = memory.monitors[1]
        monitor.consecutive_failures = 2
        script = Script(monkeypatch, b"HTTP/1.1 503 Busy\r\n\r\n")
        if case == "missing":
            memory.approve.return_value = None
        elif case == "different":
            memory.approve.return_value = URL + "/other"
        elif case == "mixed":
            dns.return_value = [V4, row("127.0.0.1", 8443)]
        elif case == "invalid":
            monitor.url += "?"
        elif case == "blank":
            monitor.url = "\t"
        elif case == "revoked":
            memory.approve.side_effect = [URL, None]
        else:
            memory.approve.side_effect = RuntimeError("synthetic detail")
        try:
            task = await single(owner)
            if case == "internal":
                with pytest.raises(RuntimeError) as err:
                    await task
                assert "synthetic detail" not in str(err.value) and not memory.rows
            elif case in ("invalid", "blank"):
                assert await task == "invalid" and not memory.rows
                assert monitor.next_check_at > NOW
            else:
                assert await task == "blocked"
                record, = memory.rows
                assert record.result == "blocked" and record.http_status is record.failure_reason is None
            assert len(script.opens) == int(case == "revoked")
            assert dns.call_count == int(case in ("mixed", "revoked"))
            assert monitor.consecutive_failures == 2 and monitor.status == "unknown"
        finally:
            await owner.aclose()

    run(scenario())


@pytest.fixture
def at_threshold(memory, monkeypatch):
    monitor = memory.monitors[1]
    monitor.status = "up"
    monitor.consecutive_failures = 2
    monitor.last_valid_check_at = PREVIOUS
    incidents = AsyncMock()
    monkeypatch.setattr(IncidentRepository, "add", incidents)
    return monitor, incidents


@pytest.mark.parametrize("case", [
    "pending", "exact", "over", "checkpoint", "comparison", "mismatch", "malformed",
    "cancel_lookup", "cancel_exit",
])
def test_authorization_boundary(case, at_threshold, memory, run, loop, dns, monkeypatch):
    monitor, incidents = at_threshold
    begin = memory.begin
    now = 100.0
    deadline = now + 5
    monkeypatch.setattr(loop, "time", lambda: now)

    def expire():
        nonlocal now
        now = deadline + (0.001 if case == "over" else 0)

    async def provider(*args):
        if memory.approve.await_count > 1:
            return URL  # A later valid grant must never promote a missed check.
        assert current_check_deadline() == deadline
        if case == "pending":
            loop.call_soon(expire)
            await asyncio.Future()
        if case == "cancel_lookup":
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        return {"mismatch": URL + "/other", "malformed": URL + "?private"}.get(case, URL)

    @asynccontextmanager
    async def transaction():
        async with begin() as session:
            yield session
            if current_check_deadline() is not None and case == "cancel_exit":
                asyncio.current_task().cancel()
                await asyncio.sleep(0)
        if current_check_deadline() is not None:
            if case == "checkpoint":
                loop.call_soon(expire)
            elif case in ("exact", "over", "mismatch", "malformed"):
                expire()

    if case == "comparison":
        parse = secure_transport.parse_target

        def finish_parse(url):
            target = parse(url)
            expire()
            return target

        monkeypatch.setattr(secure_transport, "parse_target", finish_parse)
    memory.approve.side_effect = provider
    monkeypatch.setattr(memory, "begin", transaction)

    async def scenario():
        owner = memory.dispatcher()
        script = Script(monkeypatch)
        resolver = owner._service.resolver
        submit = Mock(wraps=resolver._pool.submit)
        monkeypatch.setattr(resolver._pool, "submit", submit)
        try:
            task = await single(owner)
            if case.startswith("cancel"):
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert task.cancelled() and not memory.rows
            else:
                assert await task == "missed"
                record, = memory.rows
                assert record.result == "missed" and record.exclusion_reason is None
                assert record.failure_reason is record.http_status is record.response_time_ms is None
            assert memory.approve.await_count == 1
            assert not submit.called and not dns.called and not script.opens
            assert monitor.consecutive_failures == 2 and monitor.status == "up"
            assert monitor.last_valid_check_at == PREVIOUS and not incidents.called
        finally:
            await owner.aclose()
        assert not memory.sessions and not owner._tasks and not resolver._pending

    run(scenario())


@pytest.mark.parametrize("bad", [URL + "?private", b"private", False])
@pytest.mark.parametrize("phase", ["initial", "after_success", "after_failure"])
def test_invalid_provider_data(phase, bad, at_threshold, memory, run, dns, monkeypatch, caplog):
    monitor, incidents = at_threshold
    initial = phase == "initial"
    memory.approve.side_effect = [bad, URL] if initial else [URL, bad]

    async def scenario():
        owner = memory.dispatcher()
        head = b"HTTP/1.1 503 Busy\r\n\r\n" if phase == "after_failure" else OK + b"\r\n"
        script = Script(monkeypatch, head)
        try:
            task = await single(owner)
            with pytest.raises(RuntimeError, match="approval") as caught:
                await task
            assert caught.value.__cause__ is caught.value.__context__ is None
            assert "private" not in str(caught.value) + caplog.text
            assert not memory.rows and not incidents.called
            assert monitor.status == "up" and monitor.consecutive_failures == 2
            assert monitor.last_valid_check_at == PREVIOUS
            assert memory.approve.await_count == (1 if initial else 2)
            assert dns.call_count == len(script.opens) == script.closes == int(not initial)
        finally:
            await owner.aclose()
        assert not memory.sessions and not owner._tasks

    run(scenario())


@pytest.mark.parametrize("revoked", [False, True])
def test_read_deadline_after_authorization(revoked, at_threshold, memory, loop, run, dns, monkeypatch):
    monitor, incidents = at_threshold
    memory.approve.side_effect = [URL, None if revoked else URL]

    async def scenario():
        owner = memory.dispatcher()
        script = Script(monkeypatch)

        async def stalled_read(limit):
            deadline = current_check_deadline()
            monkeypatch.setattr(loop, "time", lambda: deadline)
            await asyncio.Future()

        script.read = stalled_read
        try:
            task = await single(owner)
            assert await task == ("blocked" if revoked else "failure")
            record, = memory.rows
            assert record.failure_reason == (None if revoked else "timeout")
            assert dns.call_count == len(script.writes) == script.closes == 1
            assert memory.approve.await_count == 2
            assert monitor.consecutive_failures == (2 if revoked else 3)
            assert monitor.status == ("up" if revoked else "down")
            assert monitor.last_valid_check_at == (PREVIOUS if revoked else NOW)
            assert incidents.await_count == int(not revoked)
        finally:
            await owner.aclose()
        assert not memory.sessions and not owner._tasks

    run(scenario())


def test_bounds_queue_cancel_and_shutdown(run, memory, dns):
    async def scenario():
        owner = memory.dispatcher(2, 2)
        resolver = owner._service.resolver
        gate = asyncio.Event()
        entered = asyncio.Queue()

        async def stall(session, mid, version):
            entered.put_nowait(mid)
            await gate.wait()
            return None

        memory.approve.side_effect = stall
        try:
            first = await owner.dispatch_due()
            assert list(first) == [1, 2, 3, 4]
            assert {await entered.get(), await entered.get()} == {1, 2}
            assert not await owner.dispatch_due()
            first[3].cancel()
            with pytest.raises(asyncio.CancelledError):
                await first[3]
            more = await owner.dispatch_due()
            assert list(more) == [3]
            close = asyncio.create_task(owner.aclose())
            with pytest.raises(asyncio.CancelledError):
                await first[4]
            assert not close.done() and entered.empty()
            close.cancel()
            with pytest.raises(asyncio.CancelledError):
                await close
            gate.set()
            await owner.aclose()
            assert more[3].cancelled() and memory.monitors[3].next_check_at is None
            assert [first[i].result() for i in (1, 2)] == ["blocked", "blocked"]
            assert resolver is owner._service.resolver and resolver._closed
            assert not owner._tasks and memory.sessions == 0
            with pytest.raises(RuntimeError):
                await owner.dispatch_due()
        finally:
            gate.set()
            await owner.aclose()

    async def bounded():
        async with asyncio.timeout(5):
            await scenario()
    run(bounded())


def test_cancel_during_network(run, memory, dns, monkeypatch):
    async def scenario():
        owner = memory.dispatcher()
        script = Script(monkeypatch)
        script.stall = "read"
        try:
            task = await single(owner)
            await script.entered.wait()
            assert not memory.sessions
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not memory.rows and script.closes == 1
            assert not owner._service.resolver._closed
        finally:
            await owner.aclose()
    run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("work", ["dns", "tls"])
def test_native_capacity_survives_cancellation(work, loop, run, memory, dns, monkeypatch):
    gate = threading.Event()
    entered = asyncio.Queue()
    calls = []
    capacity = 4 if work == "dns" else 1

    def block(*args):
        calls.append(1)
        loop.call_soon_threadsafe(entered.put_nowait, True)
        assert gate.wait(8)
        return [V4] if work == "dns" else object()

    script = Script(monkeypatch, OK + b"\r\n")
    if work == "dns":
        dns.side_effect = block
    else:
        monkeypatch.setattr(adapters, "_client_context", block)

        async def opening(*args, deadline):
            await adapters.tls_admission.get().load(deadline)
            return script

        monkeypatch.setattr(http_transport, "open_stream", opening)

    async def scenario():
        owner = memory.dispatcher()
        resolver = owner._service.resolver
        waiting = asyncio.Event()
        executor, submit = (resolver._pool, "submit") if work == "dns" else (loop, "run_in_executor")
        submitted = Mock(wraps=getattr(executor, submit))
        monkeypatch.setattr(executor, submit, submitted)
        admission = resolver._space if work == "dns" else owner._tls._slots
        method = "wait" if work == "dns" else "acquire"
        original = getattr(admission, method)

        async def observe():
            if len(calls) == capacity:
                waiting.set()
            return await original()

        monkeypatch.setattr(admission, method, observe)
        try:
            for _ in range(capacity):
                task = await single(owner)
                await entered.get()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            task = await single(owner)
            await waiting.wait()
            assert submitted.call_count == len(calls) == capacity and not memory.rows
            gate.set()
            assert await task == "success"
            assert submitted.call_count == len(calls) == capacity + 1 and len(script.writes) == 1
        finally:
            gate.set()
            await owner.aclose()
            await asyncio.to_thread(resolver._pool.shutdown, wait=True)

    run(asyncio.wait_for(scenario(), 7))


def test_overdue_schedule_uses_one_current_slot(run, memory, dns, monkeypatch):
    from datetime import timedelta

    async def scenario():
        owner = memory.dispatcher()
        script = Script(monkeypatch, OK + b"\r\n")
        monitor = memory.monitors[1]
        due = monitor.next_check_at = NOW - timedelta(days=3)
        memory.monitors = {1: monitor}
        try:
            task = await single(owner)
            assert await task == "success"
            assert memory.rows[0].scheduled_at == due
            assert monitor.next_check_at == NOW + timedelta(seconds=60)
            assert not await owner.dispatch_due()
            assert len(script.opens) == dns.call_count == 1
        finally:
            await owner.aclose()

    run(scenario())


def test_missing_monitor_and_changed_ownership(run, memory, dns):
    async def scenario():
        owner = memory.dispatcher()
        service = owner._service
        try:
            job = await service._claim(1)
            monitor = memory.monitors[1]
            monitor.next_check_at = None
            assert await service._exchange(job) == "blocked"
            assert await service._record(job, "blocked") == "superseded"
            memory.monitors[1] = None
            assert await service._record(job, "blocked") == "absent"
            assert not memory.rows and not memory.approve.called and not dns.called
        finally:
            await owner.aclose()

    run(scenario())


def test_tls_dispatcher(loop, run, memory, dns, monkeypatch):
    allow_listener(monkeypatch, PIN)
    monkeypatch.setattr(destination, "require_public", connection.require_public)

    async def scenario():
        client, server_tls = contexts(V13)
        names = []
        server_tls.set_servername_callback(lambda _, name, ctx: names.append(name))
        monkeypatch.setattr(adapters, "_client_context", lambda: client)
        accepted = loop.create_future()
        server = await asyncio.start_server(
            lambda r, w: accepted.set_result((r, w)), str(PIN), 0, ssl=server_tls,
        )
        port = server.sockets[0].getsockname()[1]
        dials = []

        async def local(sock, endpoint):
            assert endpoint == (str(PIN), port) and not dials
            dials.append(sock)
            await type(loop).sock_connect(loop, sock, endpoint)

        monkeypatch.setattr(loop, "sock_connect", local)
        url = f"https://{HOST}:{port}/health"
        memory.monitors[1].url = memory.approve.return_value = url
        dns.return_value = [row(str(PIN), port)]
        owner = memory.dispatcher()
        writer = None
        try:
            task = await single(owner)
            await asyncio.wait((task, accepted), return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                pytest.fail(f"Check ended before accept: {task.result()}")
            reader, writer = await accepted
            assert memory.sessions == 0 and names == [HOST]
            assert await reader.readuntil(b"\r\n\r\n") == (
                f"GET /health HTTP/1.1\r\nHost: {HOST}:{port}\r\nConnection: close\r\n\r\n"
            ).encode()
            writer.write(INFO + b"HTTP/1.1 204 OK\r\n\r\n")
            await writer.drain()
            assert await task == "success"
            assert dns.call_count == 1 and memory.rows[0].http_status == 204
            assert len(dials) == 1 and dials[0].fileno() == -1
            assert await reader.read() == b""
        finally:
            if writer:
                writer.close()
            server.close()
            server.abort_clients()
            await owner.aclose()
            await server.wait_closed()
    run(asyncio.wait_for(scenario(), 8))
