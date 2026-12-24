"""Synthetic DNS answers, one TLS loopback, no public lookups or connections."""

import asyncio
import socket
import threading
from ipaddress import ip_address
from unittest.mock import patch

import pytest

from backend.app.checks import adapters, connection, engine, secure_transport
from backend.app.checks.contracts import TransportFailure
from backend.app.checks.http_transport import HTTPHead
from backend.app.checks.secure_transport import get_secure_head
from backend.app.security import destination
from backend.app.security.destination import UnapprovedOrigin
from backend.app.security.ip_policy import ForbiddenAddress
from backend.app.security.url_policy import InvalidURL, parse_target
from test_adapters import HOST, allow_listener, loop
from test_resolver import URL, V4, V6, dns, run
from test_streams import PIN, V13, contexts


APPROVED = frozenset({parse_target(URL).origin})


@pytest.fixture
def http():
    with patch.object(secure_transport, "get_response_head", return_value=HTTPHead(200, 19, ())) as get:
        yield get


async def exchange(owner, url=URL, approved=APPROVED, *, seconds=4, limit=32768):
    return await get_secure_head(
        url, approved=approved, resolver=owner, max_header_bytes=limit,
        deadline=asyncio.get_running_loop().time() + seconds,
    )


def row(ip, port=8443):
    if ":" in ip:
        return (*V6[:4], (ip, port, 0, 0))
    return (*V4[:4], (ip, port))


def test_reject_before_submission(run, http, dns):
    async def scenario(create):
        owner = create()
        with pytest.raises(TypeError):
            await exchange(destination.DNSAnswer(("8.8.8.8",), ()))
        with pytest.raises(InvalidURL):
            await exchange(owner, URL + "?")
        with pytest.raises(UnapprovedOrigin):
            await exchange(owner, approved=frozenset())
        with pytest.raises(UnapprovedOrigin):
            await exchange(owner, URL.replace("8443", "443"))
        with pytest.raises(ValueError):
            await exchange(owner, limit=32769)
        with pytest.raises(TransportFailure, match="timeout"):
            await exchange(owner, seconds=-1)
        dns.assert_not_called()
        http.assert_not_awaited()

    run(scenario)


def test_literals_use_approved_pin_without_lookup(run, http, dns):
    async def scenario(create):
        for host in ("8.8.8.8", "[2606:4700:4700::1111]", "127.0.0.1"):
            raw = f"http://{host}"
            target = parse_target(raw)
            request = exchange(create(), raw, frozenset({target.origin}))
            if target.host.is_loopback:
                with pytest.raises(ForbiddenAddress):
                    await request
            else:
                await request
                snapshot, pin = http.await_args.args
                assert snapshot.target == target and snapshot.addresses == (pin,) == (target.host,)
        assert http.await_count == 2
        dns.assert_not_called()

    run(scenario)


def test_fresh_all_address_validation_and_no_fallback(run, dns, http):
    async def scenario(create):
        owner = create()
        other = row("1.1.1.1")
        dns.side_effect = [
            [V6, other, V4, other, V6], [V6], [V4, row("127.0.0.1")], [V4, other],
        ]
        assert await exchange(owner, URL.replace(HOST, HOST.upper())) == http.return_value
        snapshot, pin = http.await_args.args
        assert snapshot.target == parse_target(URL)
        assert snapshot.addresses == tuple(ip_address(r[4][0]) for r in (other, V4, V6))
        assert pin == snapshot.addresses[0]
        await exchange(owner)
        fresh, pin = http.await_args.args
        assert fresh is not snapshot and fresh.addresses == (pin,) == (ip_address(V6[4][0]),)
        with pytest.raises(ForbiddenAddress):
            await exchange(owner)
        assert dns.call_count == 3 and http.await_count == 2
        http.side_effect = TransportFailure("connection_error")
        with pytest.raises(TransportFailure, match="connection_error"):
            await exchange(owner)
        assert dns.call_count == 4 and http.await_count == 3

    run(scenario)


@pytest.mark.parametrize("addresses", [
    ["127.0.0.1"], ["::1", "10.0.0.1"], ["10.0.0.1", "8.8.8.8"],
    ["8.8.8.8", "169.254.169.254", "1.1.1.1"], ["8.8.8.8", "::1"],
    ["8.8.8.8", "fe80::1"], ["8.8.8.8", "::ffff:8.8.8.8"],
    ["8.8.8.8", "2002:808:808::1"], ["8.8.8.8", "168.63.129.16"],
])
def test_any_denied_address_blocks_exchange(run, dns, http, addresses):
    async def scenario(create):
        dns.return_value = [row(ip) for ip in addresses]
        with pytest.raises(ForbiddenAddress):
            await exchange(create())
        http.assert_not_awaited()

    run(scenario)


def test_dns_errors_and_unexpected_bug_remain_distinct(run, dns, http):
    async def scenario(create):
        owner = create()
        dns.side_effect = [[], [V4, row("malformed")], socket.gaierror("secret"), KeyError("secret")]
        for _ in range(3):
            with pytest.raises(TransportFailure, match="dns_error") as error:
                await exchange(owner)
            assert error.value.status is error.value.__context__ is None
        with pytest.raises(RuntimeError, match="Unexpected resolver error") as error:
            await exchange(owner)
        assert error.value.__context__ is None
        http.assert_not_awaited()

    run(scenario)


@pytest.mark.parametrize("cancel", [True, False])
def test_running_and_waiting_abandonment_does_not_dial(run, dns, http, cancel):
    async def scenario(create):
        owner = create(1)
        loop = asyncio.get_running_loop()
        gate = threading.Event()
        started = asyncio.Event()

        def work(*args):
            loop.call_soon_threadsafe(started.set)
            assert gate.wait(5)
            if cancel:
                raise OSError("late failure")
            return [V4]

        async def attempt(seconds):
            try:
                return await exchange(owner, seconds=seconds)
            except TransportFailure as error:
                return error

        dns.side_effect = work
        async with asyncio.TaskGroup() as group:
            try:
                active = group.create_task(attempt(4 if cancel else 0.3))
                await started.wait()
                waiting = group.create_task(attempt(4 if cancel else 0.05))
                await asyncio.sleep(0)
                if cancel:
                    waiting.cancel()
                    active.cancel()
                results = await asyncio.gather(active, waiting, return_exceptions=True)
                if cancel:
                    assert all(isinstance(r, asyncio.CancelledError) for r in results)
                else:
                    assert all(isinstance(r, TransportFailure) and r.reason == "timeout" for r in results)
                assert len(owner._pending) == dns.call_count == 1
            finally:
                gate.set()
        dns.side_effect = None
        await exchange(owner)
        assert dns.call_count == 2
        http.assert_awaited_once()

    run(scenario)


def test_cancellation_at_approval_handoff(run, dns, http):
    async def scenario(create):
        async def cancel_after_validation(*args, **kwargs):
            result = await destination.validate_destination(*args, **kwargs)
            asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
            return result

        with patch.object(secure_transport, "validate_destination", cancel_after_validation):
            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(exchange(create()))
        dns.assert_called_once()
        http.assert_not_awaited()

    run(scenario)


def test_earlier_engine_deadline_and_late_returns(run, dns, http, monkeypatch):
    async def scenario(create):
        loop = asyncio.get_running_loop()
        owner = create()
        now = loop.time()
        monkeypatch.setattr(loop, "time", lambda: now)
        deadline = now + 1.0
        token = engine._deadline.set(deadline)
        try:
            with patch.object(owner, "for_url", wraps=owner.for_url) as bind:
                await exchange(owner, limit=8192)
                bind.assert_called_once_with(URL, deadline=deadline)
                assert http.await_args.kwargs == {"deadline": deadline, "max_header_bytes": 8192}

            def late_head(*args, **kwargs):
                nonlocal now
                now = deadline
                return http.return_value

            http.side_effect = late_head
            with pytest.raises(TransportFailure, match="timeout"):
                await exchange(owner)
            now = deadline - 0.1

            def late_dns(*args):
                nonlocal now
                now = deadline
                return [V4]

            dns.side_effect = late_dns
            with pytest.raises(TransportFailure, match="timeout"):
                await exchange(owner)
            assert http.await_count == 2 and dns.call_count == 3
        finally:
            engine._deadline.reset(token)

    run(scenario)


def test_completion_just_inside_budget_and_external_http_cancellation(run, dns, http):
    async def scenario(create):
        owner = create()
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        cleaned = asyncio.Event()
        deadline = loop.time() + 4

        async def stalled(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()

        http.side_effect = stalled
        async with asyncio.TaskGroup() as group:
            job = group.create_task(exchange(owner))
            await entered.wait()
            job.cancel()
        assert job.cancelled() and cleaned.is_set()

        http.side_effect = None
        with patch.object(loop, "time", return_value=deadline - 0.1):
            head = await get_secure_head(URL, approved=APPROVED, resolver=owner, deadline=deadline)
        assert head is http.return_value and dns.call_count == http.await_count == 2

    run(scenario)


def test_approved_name_to_real_tls_and_http(run, dns, monkeypatch):
    # Only this test replaces the public predicate at all three enforcement sites.
    allow_listener(monkeypatch, PIN)
    monkeypatch.setattr(destination, "require_public", connection.require_public)

    async def scenario(create):
        loop = asyncio.get_running_loop()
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
        raw = f"https://{HOST}:{port}/probe"

        async def connect(sock, endpoint):
            assert not sockets and endpoint == (str(PIN), port)
            sockets.append(sock)
            await type(loop).sock_connect(loop, sock, endpoint)

        monkeypatch.setattr(loop, "sock_connect", connect)
        writer = None
        try:
            async with asyncio.TaskGroup() as group:
                job = group.create_task(exchange(create(), raw, frozenset({parse_target(raw).origin})))
                reader, writer = await accepted
                assert names == [HOST] and writer.get_extra_info("ssl_object") is not None
                request = await reader.readuntil(b"\r\n\r\n")
                assert request == (
                    f"GET /probe HTTP/1.1\r\nHost: {HOST}:{port}\r\nConnection: close\r\n\r\n"
                ).encode()
                writer.write(b"HTTP/1.1 204 OK\r\nX: value\r\n\r\n")
                await writer.drain()
                head = await job
                assert head.status == 204 and head.headers == ((b"X", b"value"),)
                assert sockets[0].fileno() == -1
                dns.assert_called_once_with(HOST, port, socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        finally:
            if writer:
                writer.close()
            server.close()
            server.abort_clients()
            await server.wait_closed()

    run(scenario)
