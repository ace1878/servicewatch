"""Real check_http with isolated approval, synthetic DNS and one loopback TLS test."""

import asyncio
import socket
import threading
from dataclasses import asdict, replace
from ipaddress import ip_address
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.checks import adapters, connection, http_transport
from backend.app.checks.contracts import MAX_HEAD, CheckOutcome, CheckRequest, TransportFailure
from backend.app.checks.engine import check_http, current_check_deadline
from backend.app.checks.secure_transport import SecureTransport
from backend.app.models import CheckResult
from backend.app.security import destination
from backend.app.security.destination import UnapprovedOrigin
from backend.app.security.ip_policy import ForbiddenAddress
from backend.app.security.url_policy import InvalidURL
from test_adapters import HOST, allow_listener, loop
from test_http_transport import INFO, OK, Script
from test_resolver import URL, V4, V6, dns, run
from test_secure_transport import row
from test_streams import PIN, V13, contexts


REQUEST = CheckRequest(URL)
COMPLETE = OK + b"\r\n"


def bridge(owner, provider=None):
    if provider is None:
        provider = AsyncMock(return_value=URL)
    return SecureTransport(7, 2, provider, owner)


@pytest.mark.parametrize("status", [200, 302, 503])
def test_one_fresh_pin_and_orm_shape(run, dns, monkeypatch, status):
    async def scenario(create):
        dns.return_value = [V6, V4, V4]
        script = Script(monkeypatch, f"HTTP/1.1 {status} OK\r\n\r\n".encode())
        transport = bridge(create())
        result = await check_http(REQUEST, transport)
        assert isinstance(result, CheckOutcome)
        assert result.http_status == status
        assert result.failure_reason == (None if status == 200 else "http_status")
        assert 0 <= result.response_time_ms <= result.elapsed_ms
        assert len(script.opens) == len(script.writes) == script.closes == dns.call_count == 1
        snapshot, pin, _ = script.opens[0]
        assert snapshot.target.host == HOST and pin == ip_address(V4[4][0])
        assert f"Host: {HOST}:8443\r\n".encode() in script.writes[0]
        record = CheckResult(
            monitor_id=transport.monitor_id, url_version=transport.url_version,
            url_snapshot=URL, config_generation=3, scheduled_at=result.started_at, **asdict(result),
        )
        assert (record.monitor_id, record.url_version, record.url_snapshot) == (7, 2, URL)
        assert record.result == result.result and record.http_status == status

    run(scenario)


@pytest.mark.parametrize("reason", ["dns_error", "connection_error", "tls_error", "timeout"])
def test_network_failures(run, dns, monkeypatch, reason):
    async def scenario(create):
        opening = AsyncMock(side_effect=TransportFailure(reason))
        monkeypatch.setattr(http_transport, "open_stream", opening)
        if reason == "dns_error":
            dns.side_effect = socket.gaierror("private lookup detail")
        outcome = await check_http(REQUEST, bridge(create()))
        assert outcome.result == "failure" and outcome.failure_reason == reason
        assert outcome.response_time_ms is outcome.http_status is None
        assert opening.await_count == (0 if reason == "dns_error" else 1)
        assert "private" not in repr(outcome)

    run(scenario)


def test_header_budget_before_dns_and_cumulative_limit(run, dns, monkeypatch):
    async def scenario(create):
        transport = bridge(create())
        assert MAX_HEAD == REQUEST.max_header_bytes == 32768
        for limit in (0, -1, 32769, True, 1.0, "1"):
            with pytest.raises(ValueError):
                replace(REQUEST, max_header_bytes=limit)
            with pytest.raises(ValueError):
                async with transport.get(URL, max_header_bytes=limit, follow_redirects=False):
                    pytest.fail("Invalid limit accepted")
        with pytest.raises(ValueError, match="Redirects"):
            async with transport.get(URL, max_header_bytes=1, follow_redirects=True):
                pytest.fail("Redirect flag accepted")
        transport.approved_url.assert_not_called()
        dns.assert_not_called()

        prefix = INFO + OK + (b"X:" + b"a" * 8188 + b"\r\n") * 3
        response = prefix + b"Y:" + b"b" * (32768 - len(prefix) - 6) + b"\r\n\r\n"
        assert len(response) == 32768
        for limit, reason, status in [(1, "header_limit", None), (32767, "header_limit", 200), (32768, None, 200)]:
            script = Script(monkeypatch, response)
            result = await check_http(replace(REQUEST, max_header_bytes=limit), transport)
            assert (result.failure_reason, result.http_status) == (reason, status)
            assert (result.response_time_ms is None) == bool(reason)
            assert script.closes == 1

    run(scenario)


def test_current_approval_bound_to_monitor_and_version(run, dns, monkeypatch):
    async def scenario(create):
        active = {(7, 2): URL.replace(HOST, HOST.upper())}
        provider = AsyncMock(side_effect=lambda monitor, version: active.get((monitor, version)))
        transport = bridge(create(), provider)
        script = Script(monkeypatch, COMPLETE)
        for field in ("monitor_id", "url_version"):
            with pytest.raises(ValueError):
                replace(transport, **{field: True})
        for other in (replace(transport, monitor_id=8), replace(transport, url_version=1)):
            with pytest.raises(UnapprovedOrigin):
                await check_http(REQUEST, other)
        for raw in (URL.replace("https", "http"), URL.replace(HOST, "other.invalid"),
                    URL.replace("8443", "8444"), URL + "/other"):
            with pytest.raises(UnapprovedOrigin):
                await check_http(CheckRequest(raw), transport)
        with pytest.raises(InvalidURL) as caught:
            await check_http(CheckRequest(URL + "?private"), transport)
        assert "private" not in repr(caught.value)
        dns.assert_not_called()
        assert not script.opens
        assert (await check_http(REQUEST, transport)).result == "success"
        active.clear()
        with pytest.raises(UnapprovedOrigin):
            await check_http(REQUEST, transport)
        assert provider.await_count == 8 and len(script.opens) == dns.call_count == 1

    run(scenario)


def test_fresh_mixed_answer_is_policy_rejection(run, dns, monkeypatch):
    async def scenario(create):
        dns.side_effect = [[V4], [V4, row("10.0.0.1"), V6]]
        script = Script(monkeypatch, COMPLETE)
        transport = bridge(create())
        await check_http(REQUEST, transport)
        with pytest.raises(ForbiddenAddress) as caught:
            await check_http(REQUEST, transport)
        assert "10.0.0.1" not in repr(caught.value)
        assert len(script.opens) == 1 and dns.call_count == 2

    run(scenario)


def test_provider_and_programming_errors_are_not_outages(run, dns, monkeypatch):
    async def scenario(create):
        owner = create()
        for exc in (ValueError("private"), TransportFailure("connection_error"), TimeoutError("private")):
            with pytest.raises(RuntimeError, match="approval lookup") as caught:
                await check_http(REQUEST, bridge(owner, AsyncMock(side_effect=exc)))
            assert caught.value.__context__ is None and "private" not in repr(caught.value)
        dns.assert_not_called()
        script = Script(monkeypatch)
        script.read = AsyncMock(side_effect=LookupError)
        script.bad_close = True
        with pytest.raises(LookupError) as caught:
            await check_http(REQUEST, bridge(owner))
        assert script.closes == 1 and caught.value.__notes__ == ["Stream cleanup failed."]

    run(scenario)


@pytest.mark.parametrize("late", [False, True])
def test_head_arrival_excludes_close_and_shares_deadline(run, loop, dns, monkeypatch, late):
    async def scenario(create):
        owner = create()
        ticks = 0
        start = loop.time()
        deadline = start + 5
        monkeypatch.setattr(loop, "time", lambda: start + ticks / 1_000_000_000)

        async def approve(*args):
            nonlocal ticks
            assert current_check_deadline() == deadline
            ticks = 100_000
            return URL

        def finish_dns():
            nonlocal ticks
            ticks += 100_000

        def lookup(*args):
            loop.call_soon_threadsafe(finish_dns)
            return [V4]

        dns.side_effect = lookup
        script = Script(monkeypatch, INFO, OK, b"X: value\r\n\r", b"\n")
        read = script.read

        async def advance(limit):
            nonlocal ticks
            assert current_check_deadline() == deadline
            ticks += 400_000
            return await read(limit)

        def close():
            nonlocal ticks
            assert not script.chunks and ticks == 2_000_000
            ticks = 5_001_000_000 if late else 9_000_000

        script.read, script.close = advance, close
        original = http_transport.open_stream

        async def connect(*args, **kwargs):
            nonlocal ticks
            assert ticks == 200_000 and dns.call_count == 1 and kwargs["deadline"] == deadline
            ticks += 200_000
            return await original(*args, **kwargs)

        monkeypatch.setattr(http_transport, "open_stream", connect)
        with patch.object(owner, "for_url", wraps=owner.for_url) as bind:
            result = await check_http(REQUEST, bridge(owner, approve), clock_ns=lambda: ticks)
            bind.assert_called_once_with(URL, deadline=deadline)
        assert current_check_deadline() is None and result.http_status == 200
        actual = result.failure_reason, result.response_time_ms, result.elapsed_ms
        assert actual == (("timeout", None, 5001) if late else (None, 2, 9))

    run(scenario)


def test_concurrent_checks_have_independent_arrival_times(run, dns, monkeypatch):
    async def scenario(create):
        owner = create()
        entered, release = asyncio.Event(), asyncio.Event()
        ticks = {}

        async def open_fake(snapshot, address, *, deadline):
            delay = 2 if snapshot.target.path == "/probe" else 4
            stream = AsyncMock()

            async def read(limit):
                if delay == 2:
                    entered.set()
                    await release.wait()
                ticks[delay] = delay
                return COMPLETE

            stream.read = read
            stream.close = lambda: ticks.update({delay: delay + 7})
            return stream

        monkeypatch.setattr(http_transport, "open_stream", open_fake)

        async def check(url, delay):
            return await check_http(
                CheckRequest(url), bridge(owner, AsyncMock(return_value=url)),
                clock_ns=lambda: ticks.get(delay, 0) * 1_000_000,
            )

        async with asyncio.TaskGroup() as group:
            first = group.create_task(check(URL, 2))
            await entered.wait()
            second = await check(URL + "/other", 4)
            release.set()
        assert (first.result().response_time_ms, first.result().elapsed_ms) == (2, 9)
        assert (second.response_time_ms, second.elapsed_ms) == (4, 11)

    run(scenario)


def test_approval_timeout_and_external_cancellation(run, dns):
    async def scenario(create):
        entered = asyncio.Event()

        async def stall(*args):
            entered.set()
            await asyncio.Future()

        transport = bridge(create(), stall)
        result = await check_http(replace(REQUEST, timeout_seconds=0.04), transport)
        assert result.failure_reason == "timeout" and entered.is_set()
        entered.clear()
        async with asyncio.TaskGroup() as group:
            task = group.create_task(check_http(REQUEST, transport))
            await entered.wait()
            task.cancel()
        assert task.cancelled()
        dns.assert_not_called()

    run(scenario)


def test_stalled_response_and_external_cancellation(run, dns, monkeypatch):
    async def scenario(create):
        transport = bridge(create())
        script = Script(monkeypatch, INFO, OK)
        script.stall = "read"
        result = await check_http(replace(REQUEST, timeout_seconds=0.25), transport)
        assert result.failure_reason == "timeout" and result.response_time_ms is None
        assert script.entered.is_set() and script.closes == 1

        script = Script(monkeypatch)
        script.stall = "write"
        script.bad_close = True
        async with asyncio.TaskGroup() as group:
            task = group.create_task(check_http(REQUEST, transport))
            await script.entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as caught:
                await task
        assert caught.value.__notes__ == ["Stream cleanup failed."] and script.closes == 1

    run(scenario)


def test_cancel_during_close_propagates(run, dns, monkeypatch):
    async def scenario(create):
        script = Script(monkeypatch, COMPLETE)

        def cancel():
            script.closes += 1
            asyncio.current_task().cancel()

        script.close = cancel
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(check_http(REQUEST, bridge(create())))
        assert script.closes == 1

    run(scenario)


@pytest.mark.parametrize("shutdown", [False, True])
def test_shared_resolver_capacity_and_shutdown(run, loop, dns, monkeypatch, shutdown):
    async def scenario(create):
        owner = create(1)
        transport = bridge(owner)
        gate = threading.Event()
        entered = asyncio.Event()
        script = Script(monkeypatch, COMPLETE)

        def block(*args):
            loop.call_soon_threadsafe(entered.set)
            assert gate.wait(5)
            return [V4]

        dns.side_effect = block
        async with asyncio.TaskGroup() as group:
            try:
                running = group.create_task(check_http(REQUEST, transport))
                await entered.wait()
                running.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await running
                waiting = await check_http(replace(REQUEST, timeout_seconds=0.05), transport)
                assert waiting.failure_reason == "timeout"
                assert len(owner._pending) == dns.call_count == 1 and not script.opens
                if shutdown:
                    owner.close()
                    with pytest.raises(RuntimeError, match="closed"):
                        await check_http(REQUEST, transport)
                    assert transport.approved_url.await_count == 2
            finally:
                gate.set()
        if not shutdown:
            assert (await check_http(REQUEST, transport)).result == "success"
            assert dns.call_count == 2 and len(script.opens) == 1
        else:
            assert not script.opens

    run(scenario)


def test_real_engine_tls_loopback(run, loop, dns, monkeypatch):
    allow_listener(monkeypatch, PIN)
    monkeypatch.setattr(destination, "require_public", connection.require_public)

    async def scenario(create):
        client, server_context = contexts(V13)
        monkeypatch.setattr(adapters, "_client_context", lambda: client)
        names, sockets = [], []
        server_context.set_servername_callback(lambda _, name, ctx: names.append(name))
        accepted = loop.create_future()
        server = await asyncio.start_server(
            lambda r, w: accepted.set_result((r, w)), str(PIN), 0, ssl=server_context,
        )
        port = server.sockets[0].getsockname()[1]
        dns.return_value = [row(str(PIN), port)]
        url = f"https://{HOST}:{port}/probe"
        provider = AsyncMock(return_value=url)
        transport = bridge(create(), provider)

        handshake = adapters._SocketConnection.handshake

        async def verify_handshake(handle, identity, deadline):
            assert deadline == current_check_deadline() and identity.reference == HOST
            await handshake(handle, identity, deadline)

        monkeypatch.setattr(adapters._SocketConnection, "handshake", verify_handshake)

        async def connect(sock, endpoint):
            assert not sockets and endpoint == (str(PIN), port)
            sockets.append(sock)
            await type(loop).sock_connect(loop, sock, endpoint)

        monkeypatch.setattr(loop, "sock_connect", connect)
        writer = None
        try:
            async with asyncio.TaskGroup() as group:
                task = group.create_task(check_http(CheckRequest(url), transport))
                reader, writer = await accepted
                assert names == [HOST] and writer.get_extra_info("ssl_object") is not None
                assert await reader.readuntil(b"\r\n\r\n") == (
                    f"GET /probe HTTP/1.1\r\nHost: {HOST}:{port}\r\nConnection: close\r\n\r\n"
                ).encode()
                provider.return_value = None  # In-flight exchange keeps its approval.
                writer.write(INFO + b"HTTP/1.1 204 OK\r\n\r\n")
                await writer.drain()
                outcome = await task
                assert (outcome.result, outcome.http_status) == ("success", 204)
                assert sockets[0].fileno() == -1
                with pytest.raises(UnapprovedOrigin):
                    await check_http(CheckRequest(url), transport)
                dns.assert_called_once_with(HOST, port, socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        finally:
            if writer:
                writer.close()
            server.close()
            server.abort_clients()
            await server.wait_closed()

    run(scenario)
