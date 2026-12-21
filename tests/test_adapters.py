"""Loopback-only sockets and injected failures. No public endpoint is dialed."""

import asyncio
import socket
import ssl
from ipaddress import ip_address
from pathlib import Path

import pytest

from backend.app.checks import adapters, connection
from backend.app.checks.connection import PeerVerificationError
from backend.app.checks.contracts import TransportFailure
from backend.app.security.destination import Destination
from backend.app.security.ip_policy import ForbiddenAddress
from backend.app.security.url_policy import parse_target


FIXTURES = Path(__file__).with_name("fixtures")
HOST = "monitor.example.invalid"
V4, V6 = ip_address("8.8.8.8"), ip_address("2606:4700:4700::1111")


def target(host, address, port, scheme="https"):
    authority = f"[{host}]" if ":" in host else host
    return Destination(parse_target(f"{scheme}://{authority}:{port}/"), (address,))


@pytest.fixture
def loop(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected resolution or network access")

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        loop = runner.get_loop()
        errors = []
        loop.set_exception_handler(lambda _, context: errors.append(context["message"]))
        with monkeypatch.context() as guard:
            for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "create_connection"):
                guard.setattr(socket, name, forbidden)
            guard.setattr(loop, "getaddrinfo", forbidden)
            guard.setattr(loop, "sock_connect", forbidden)
            yield loop
            assert not asyncio.all_tasks(loop)
        assert not errors


@pytest.fixture
def run(loop):
    return loop.run_until_complete


def test_production_policy_rejects_disallowed_addresses_before_socket_creation(run, monkeypatch):
    def unexpected(*args):
        pytest.fail("Socket allocated for forbidden address")

    monkeypatch.setattr(adapters, "_SocketConnection", unexpected)

    async def scenario():
        for raw in ("127.0.0.1", "::1", "10.0.0.1", "::ffff:8.8.8.8", f"{V6}%1"):
            pin = ip_address(raw)
            with pytest.raises(ForbiddenAddress):
                await adapters.open_connection(target(HOST, pin, 443), pin,
                                               deadline=asyncio.get_running_loop().time() + 5)
        with pytest.raises(TransportFailure, match="timeout"):
            await adapters.open_connection(target(HOST, V4, 443), V4, deadline=0.0)

    run(scenario())


def allow_listener(monkeypatch, pin):
    def only_loopback(candidate):
        assert candidate == pin and candidate.is_loopback

    # Replace only the public-address predicate, in this test, for this listener.
    monkeypatch.setattr(adapters, "require_public", only_loopback)
    monkeypatch.setattr(connection, "require_public", only_loopback)


@pytest.mark.parametrize("ip,host,trust,error", [
    ("127.0.0.1", HOST, True, None),
    ("::1", HOST, True, None),
    ("127.0.0.1", "127.0.0.1", True, None),
    ("::1", "::1", True, None),
    ("127.0.0.1", "wrong.example.invalid", True, "dns"),
    ("127.0.0.2", "127.0.0.2", True, "ip"),
    ("127.0.0.1", HOST, False, "chain"),
    ("127.0.0.1", HOST, False, "plain"),
])
def test_real_loopback(run, monkeypatch, ip, host, trust, error):
    pin = ip_address(ip)
    family = socket.AF_INET6 if pin.version == 6 else socket.AF_INET
    plain = error == "plain"
    sni, dials, clients, failures, peers = [], [], [], [], []

    allow_listener(monkeypatch, pin)
    if plain:
        monkeypatch.setattr(adapters, "_client_context", lambda: pytest.fail("Unexpected TLS"))
    elif trust:
        monkeypatch.setattr(adapters, "_client_context", lambda: ssl.create_default_context(
            cafile=FIXTURES / "loopback-ca.pem",
        ))

    original = adapters._SocketConnection.handshake
    actual_peer = adapters._SocketConnection.peer_address

    def inspect_peer(handle):
        real = actual_peer(handle)
        peers.append((handle.sock, real, handle.session is not None))
        return real

    async def inspect_tls(handle, identity, deadline):
        assert len(peers) == 2 and all(p[0] is handle.sock for p in peers)
        try:
            await original(handle, identity, deadline)
        except ssl.SSLCertVerificationError as exc:
            failures.append(exc.verify_code)
            raise

    monkeypatch.setattr(adapters._SocketConnection, "peer_address", inspect_peer)
    monkeypatch.setattr(adapters._SocketConnection, "handshake", inspect_tls)

    async def scenario():
        loop = asyncio.get_running_loop()
        accepted = asyncio.Event()
        server_context = None
        if not plain:
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_context.load_cert_chain(FIXTURES / "loopback-server.pem")
            server_context.sni_callback = lambda obj, name, context: sni.append(name)

        def accept(reader, writer):
            clients.append(writer)
            accepted.set()

        server = await asyncio.start_server(accept, ip, 0, family=family, ssl=server_context)
        port = server.sockets[0].getsockname()[1]

        async def local_connect(sock, endpoint):
            assert endpoint == (ip, port) and not dials
            assert sock.family == family and not sock.getblocking()
            dials.append(sock)
            await type(loop).sock_connect(loop, sock, endpoint)

        monkeypatch.setattr(loop, "sock_connect", local_connect)
        dest = target(host, pin, port, "http" if plain else "https")
        try:
            async with asyncio.timeout(10):
                operation = adapters.open_connection(dest, pin, deadline=loop.time() + 8)
                if error and not plain:
                    with pytest.raises(TransportFailure, match="tls_error") as caught:
                        await operation
                    assert caught.value.__context__ is caught.value.__cause__ is None
                    assert len(failures) == 1
                    if error == "chain":
                        assert failures[0] in (19, 20, 21)
                    else:
                        assert failures == [62 if error == "dns" else 64]
                else:
                    result = await operation
                    try:
                        await accepted.wait()
                        assert len(clients) == 1 and result.target.host == dest.target.host
                        assert clients[0].get_extra_info("peername")[:2] == dials[0].getsockname()[:2]
                        if plain:
                            assert result.tls is result.connection.session is None
                        else:
                            assert result.connection.session.getpeercert()
                            assert len(peers) == 3
                            assert peers[-1] == (dials[0], (ip, port), True)
                    finally:
                        result.connection.close()
                    assert result.connection.session is None
                    assert result.connection.incoming is result.connection.outgoing is None
                assert len(dials) == 1 and dials[0].fileno() == -1
                assert all(sock is dials[0] and peer == (ip, port) for sock, peer, _ in peers)
                assert sni == ([] if plain else [None if host == ip else host])
        finally:
            server.close()
            server.abort_clients()
            async with asyncio.timeout(3):
                await server.wait_closed()

    run(scenario())


@pytest.fixture
def fake_io(loop, monkeypatch):
    """Fake the socket and dial, guard TLS entry and retain both peer checks."""
    handles = []

    class Socket:
        def __init__(self, family, kind, proto):
            assert kind == socket.SOCK_STREAM and proto == socket.IPPROTO_TCP
            self.family = family
            self.closes = 0
            self.reads = 0
            self.bad_close = False
            handles.append(self)

        def setblocking(self, enabled):
            assert enabled is False

        def getpeername(self):
            self.reads += 1
            return self.peer

        def close(self):
            self.closes += 1
            if self.bad_close:
                raise OSError("synthetic cleanup detail")

    async def dial(sock, endpoint):
        assert endpoint == (str(V4), 8443)
        sock.peer = endpoint

    async def no_tls(*args):
        pytest.fail("TLS began before TCP verification")

    monkeypatch.setattr(socket, "socket", Socket)
    monkeypatch.setattr(loop, "sock_connect", dial)
    monkeypatch.setattr(adapters._SocketConnection, "handshake", no_tls)
    yield handles
    assert all(handle.closes == 1 for handle in handles)


async def attempt(pin=V4, seconds=2):
    deadline = asyncio.get_running_loop().time() + seconds
    return await adapters.open_connection(target(HOST, pin, 8443), pin, deadline=deadline)


@pytest.mark.parametrize("pin,peer", [
    (V4, ("1.1.1.1", 8443)), (V4, (str(V4), 443)), (V4, ("127.0.0.1", 8443)),
    (V4, ("::ffff:8.8.8.8", 8443)), (V4, None), (V4, ("not-an-ip", 8443)),
    (V6, (str(V6), 8443, 0, 1)), (V6, (str(V6), 8443)),
    (V6, (str(V6), 8443, "bad", 0)), (V6, (str(V6) + "%1", 8443, 0, 0)),
])
def test_peer_rejection_precedes_tls(run, loop, fake_io, monkeypatch, pin, peer):
    async def dial(sock, endpoint):
        assert endpoint == (str(pin), 8443)
        sock.peer = peer

    monkeypatch.setattr(loop, "sock_connect", dial)
    with pytest.raises(PeerVerificationError):
        run(attempt(pin))
    assert len(fake_io) == 1 and fake_io[0].reads == 1


@pytest.mark.parametrize("after", [None, ("1.1.1.1", 8443), (str(V4), 80)])
def test_peer_must_still_match_after_tls(run, fake_io, monkeypatch, after):
    async def change(handle, identity, deadline):
        assert handle.sock.reads == 2
        handle.sock.peer = after

    monkeypatch.setattr(adapters._SocketConnection, "handshake", change)
    with pytest.raises(PeerVerificationError):
        run(attempt())
    assert fake_io[0].reads == 3


def test_tcp_failure_preserved_when_close_raises(run, loop, fake_io, monkeypatch):
    async def fail(sock, endpoint):
        sock.bad_close = True
        raise ConnectionRefusedError("synthetic sensitive endpoint")

    monkeypatch.setattr(loop, "sock_connect", fail)
    with pytest.raises(TransportFailure) as caught:
        run(attempt())
    assert caught.value.reason == "connection_error" and len(fake_io) == 1
    assert caught.value.__context__ is caught.value.__cause__ is None
    assert caught.value.__notes__ == ["Connection cleanup failed."]


@pytest.mark.parametrize("phase", ["tcp", "transition", "handshake", "handoff"])
def test_cancel_at_ownership_boundaries(run, fake_io, monkeypatch, phase):
    entered = asyncio.Event()

    async def dial(sock, endpoint):
        sock.peer = endpoint
        sock.bad_close = True
        if phase == "tcp":
            entered.set()
            await asyncio.Event().wait()

    def peer(handle):
        pair = handle.sock.getpeername()
        if phase == "transition" and handle.sock.reads == 2:
            asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
        return pair

    async def handshake(handle, identity, deadline):
        assert phase in ("handshake", "handoff")
        entered.set()
        if phase == "handshake":
            await asyncio.Event().wait()
        else:
            asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)

    async def scenario():
        monkeypatch.setattr(asyncio.get_running_loop(), "sock_connect", dial)
        monkeypatch.setattr(adapters._SocketConnection, "peer_address", peer)
        monkeypatch.setattr(adapters._SocketConnection, "handshake", handshake)
        async with asyncio.timeout(4):
            task = asyncio.create_task(attempt())
            if phase in ("tcp", "handshake"):
                await entered.wait()
                task.cancel()
            with pytest.raises(asyncio.CancelledError) as caught:
                await task
            assert task.cancelled() and len(fake_io) == 1
            assert caught.value.__notes__ == ["Connection cleanup failed."]

    run(scenario())


@pytest.mark.parametrize("phase", ["tcp", "tls", "outer"])
def test_stalled_phase_timeout(run, fake_io, monkeypatch, phase):
    async def stall(*args):
        await asyncio.Event().wait()

    async def scenario():
        if phase == "tcp":
            monkeypatch.setattr(asyncio.get_running_loop(), "sock_connect", stall)
        else:
            monkeypatch.setattr(adapters._SocketConnection, "handshake", stall)
        if phase == "outer":
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    await attempt()
        else:
            with pytest.raises(TransportFailure, match="timeout"):
                await attempt(seconds=0.05)
        assert len(fake_io) == 1

    run(scenario())


def test_independent_absolute_budgets_across_tcp_and_tls(run, fake_io, monkeypatch):
    original = adapters._TCPConnector.connect
    both = asyncio.Barrier(2)

    async def capture(connector, address, port, *, deadline):
        handle = await original(connector, address, port, deadline=deadline)
        handle.sock.deadline = deadline
        return handle

    async def handshake(handle, identity, deadline):
        await both.wait()
        assert deadline == handle.sock.deadline

    async def scenario():
        monkeypatch.setattr(adapters._TCPConnector, "connect", capture)
        monkeypatch.setattr(adapters._SocketConnection, "handshake", handshake)
        async with asyncio.timeout(4):
            results = await asyncio.gather(attempt(seconds=2), attempt(seconds=5))
        try:
            assert len(fake_io) == 2
            assert fake_io[1].deadline - fake_io[0].deadline >= 3
            assert all(sock.reads == 3 and not sock.closes for sock in fake_io)
        finally:
            for result in results:
                result.connection.close()

    run(scenario())


def test_real_client_hello_cancellation_closes_the_socket(run, loop, monkeypatch):
    ip = "127.0.0.1"
    pin = ip_address(ip)
    allow_listener(monkeypatch, pin)
    clients = []

    async def scenario():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setblocking(False)
            listener.bind((ip, 0))
            listener.listen(1)
            endpoint = listener.getsockname()

            async def dial(sock, address):
                assert address == endpoint and not clients
                clients.append(sock)
                await type(loop).sock_connect(loop, sock, address)

            monkeypatch.setattr(loop, "sock_connect", dial)
            dest = target(HOST, pin, endpoint[1])
            async with asyncio.timeout(8), asyncio.TaskGroup() as group:
                client = group.create_task(adapters.open_connection(dest, pin, deadline=loop.time() + 6))
                peer, _ = await loop.sock_accept(listener)
                with peer:
                    # Wait for an actual TLS handshake record, then withhold the server flight.
                    assert await loop.sock_recv(peer, 1) == b"\x16"
                    client.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await client
                    assert clients[0].fileno() == -1
                    while await loop.sock_recv(peer, 16384):
                        pass

    run(scenario())


def test_default_context_requires_verification():
    context = adapters._client_context()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert not context.hostname_checks_common_name
    assert context.keylog_filename is None
