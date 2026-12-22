"""Application stream tests. All actual dialing is restricted to loopback."""

import asyncio
import socket
import ssl
from ipaddress import ip_address

import pytest

from backend.app.checks import adapters, engine, streams
from backend.app.checks.contracts import TransportFailure
from test_adapters import FIXTURES, HOST, allow_listener, target


PIN = ip_address("127.0.0.1")
V12, V13 = ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3


@pytest.fixture
def run(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected DNS or socket connection")

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        loop = runner.get_loop()
        errors = []
        loop.set_exception_handler(lambda _, context: errors.append(context["message"]))
        monkeypatch.setattr(socket, "getaddrinfo", forbidden)
        monkeypatch.setattr(loop, "getaddrinfo", forbidden)
        monkeypatch.setattr(loop, "sock_connect", forbidden)
        allow_listener(monkeypatch, PIN)

        async def bounded(scenario):
            async with asyncio.timeout(8):
                await scenario()

        yield lambda scenario: runner.run(bounded(scenario))
        assert not asyncio.all_tasks(loop)
    assert not errors


def contexts(version):
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(FIXTURES / "loopback-server.pem")
    client = ssl.create_default_context(cafile=FIXTURES / "loopback-ca.pem")
    for context in (server, client):
        context.minimum_version = context.maximum_version = version
    return client, server


@pytest.mark.parametrize("version", [None, V12, V13])
def test_socket_exchange(run, monkeypatch, version):
    async def scenario():
        loop = asyncio.get_running_loop()
        accepted = loop.create_future()
        server_context = None
        if version:
            client, server_context = contexts(version)
            monkeypatch.setattr(adapters, "_client_context", lambda: client)
        server = await asyncio.start_server(
            lambda r, w: accepted.set_result((r, w)), str(PIN), 0, ssl=server_context,
        )
        port = server.sockets[0].getsockname()[1]
        sockets = []
        wire = []
        send = loop.sock_sendall

        async def connect(sock, endpoint):
            assert not sockets and endpoint == (str(PIN), port)
            sockets.append(sock)
            await type(loop).sock_connect(loop, sock, endpoint)

        class ShortSend:
            """Cap each real send, leaving the Selector loop to finish the buffer."""

            def __init__(self, sock):
                self.sock = sock
                self.calls = 0

            def fileno(self):
                return self.sock.fileno()

            def gettimeout(self):
                return self.sock.gettimeout()

            def send(self, view):
                self.calls += 1
                return self.sock.send(view[:700])

        async def observe(sock, data):
            assert sock is sockets[0]
            wire.append(bytes(data))
            limited = ShortSend(sock)
            await send(limited, data)
            if len(data) > 700:
                assert limited.calls > 1

        monkeypatch.setattr(loop, "sock_connect", connect)
        monkeypatch.setattr(loop, "sock_sendall", observe)
        dest = target(HOST, PIN, port, "https" if version else "http")
        try:
            deadline = loop.time() + 5
            stream = await streams.open_stream(dest, PIN, deadline=deadline)
            try:
                assert stream._deadline == deadline
                reader, writer = await accepted
                handle = stream._handle
                state = handle.session, handle.incoming, handle.outgoing
                if version:
                    assert handle.session.version() == ("TLSv1.2" if version == V12 else "TLSv1.3")
                for message in (b"opaque-application-marker", bytes(range(256)) * 190):
                    wire.clear()
                    await stream.write_all(message)
                    assert await reader.readexactly(len(message)) == message
                    if version:
                        assert message[:24] not in b"".join(wire)
                        assert not handle.outgoing.pending
                    else:
                        assert b"".join(wire) == message
                    writer.write(message)
                    await writer.drain()
                    received = bytearray(await stream.read(3))
                    assert 0 < len(received) <= 3
                    while len(received) < len(message):
                        block = await stream.read(4096)
                        assert 0 < len(block) <= 4096
                        received.extend(block)
                    assert received == message
                assert state == (handle.session, handle.incoming, handle.outgoing)
                writer.close()
                assert await stream.read(1) == await stream.read(1) == b""
                with pytest.raises(RuntimeError):
                    await stream.write_all(b"x")
            finally:
                stream.close()
                stream.close()
            assert sockets[0].fileno() == -1
            assert handle.session is handle.incoming is handle.outgoing is None
        finally:
            server.close()
            server.abort_clients()
            await server.wait_closed()

    run(scenario)


class MemoryPeer:
    """Real TLS endpoints. Replace only dial, peer metadata and encrypted wire."""

    def __init__(self, monkeypatch):
        self.client, server = contexts(V13)
        self.incoming, self.outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.session = server.wrap_bio(self.incoming, self.outgoing, server_side=True)
        self.handshaken = False
        self.eof = False
        self.reads = []
        self.dials = 0
        self.fragment = 257
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(adapters, "_client_context", lambda: self.client)
        monkeypatch.setattr(adapters._SocketConnection, "peer_address", lambda _: (str(PIN), 443))
        monkeypatch.setattr(loop, "sock_connect", self.connect)
        monkeypatch.setattr(loop, "sock_recv", self.receive)
        monkeypatch.setattr(loop, "sock_sendall", self.send)

    async def connect(self, sock, endpoint):
        self.dials += 1
        assert self.dials == 1 and endpoint == (str(PIN), 443)
        self.sock = sock

    async def send(self, sock, data):
        assert sock is self.sock
        self.incoming.write(data)
        if not self.handshaken:
            try:
                self.session.do_handshake()
            except ssl.SSLWantReadError:
                return
            self.handshaken = True

    async def receive(self, sock, limit):
        assert sock is self.sock and 0 < limit <= 16384
        self.reads.append(limit)
        assert self.outgoing.pending or self.eof
        return self.outgoing.read(min(limit, self.fragment))

    async def open(self):
        stream = await streams.open_stream(
            target(HOST, PIN, 443), PIN, deadline=asyncio.get_running_loop().time() + 4,
        )
        assert self.handshaken and self.outgoing.pending  # TLS 1.3 session tickets
        return stream


def test_fragmented_tls_tickets_buffered_data_and_close_notify(run, monkeypatch):
    async def scenario():
        peer = MemoryPeer(monkeypatch)
        stream = await peer.open()
        try:
            h = stream._handle
            # Simulate encrypted records read ahead together with the last flight.
            h.incoming.write(peer.outgoing.read())
            peer.session.write(b"first")
            h.incoming.write(peer.outgoing.read())
            before = len(peer.reads)
            assert await stream.read(2) == b"fi"
            assert h.session.pending() == 3
            assert await stream.read(9) == b"rst"
            assert len(peer.reads) == before
            assert h.session.session.has_ticket
            peer.fragment = 37
            data = bytes(range(256)) * 64
            peer.session.write(data)
            assert await stream.read(streams.MAX_READ) == data
            assert len(peer.reads) > before + 1
            await stream.write_all(b"reply")
            assert peer.session.read(5) == b"reply"
            with pytest.raises(ssl.SSLWantReadError):
                peer.session.unwrap()
            assert await stream.read(1) == b""
        finally:
            stream.close()

    run(scenario)


@pytest.mark.parametrize("ending", ["raw", "truncated", "corrupt"])
def test_tls_failure_after_authenticated_bytes(run, monkeypatch, ending):
    async def scenario():
        peer = MemoryPeer(monkeypatch)
        stream = await peer.open()
        try:
            peer.session.write(b"authenticated")
            assert await stream.read(100) == b"authenticated"
            if ending != "raw":
                peer.session.write(b"damaged")
                record = bytearray(peer.outgoing.read())
                record[-1] ^= 1
                peer.outgoing.write(record[:-1] if ending == "truncated" else record)
            peer.eof = True
            with pytest.raises(TransportFailure, match="tls_error") as err:
                await stream.read(42)
            assert err.value.__context__ is err.value.__cause__ is None
            assert peer.sock.fileno() == -1 and stream._handle.session is None
            with pytest.raises(RuntimeError):
                await stream.read(1)
        finally:
            stream.close()

    run(scenario)


class Scripted:
    """Inject an already owned handle. The fake wire never calls a socket API."""

    def __init__(self, monkeypatch, *, tls=False, seconds=4):
        self.loop = asyncio.get_running_loop()
        self.closes = 0
        self.bad_close = False
        self.sock = object()
        self.session = self if tls else None
        self.incoming = ssl.MemoryBIO() if tls else None
        self.outgoing = ssl.MemoryBIO() if tls else None
        self.stream = streams._Stream(self, tls, self.loop.time() + seconds)
        self.sent = []
        self.received = []
        self.writes = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        monkeypatch.setattr(self.loop, "sock_recv", self.recv)
        monkeypatch.setattr(self.loop, "sock_sendall", self.send)

    def close(self):
        self.closes += 1
        self.session = self.incoming = self.outgoing = None
        if self.bad_close:
            raise OSError("sensitive cleanup detail")

    async def recv(self, sock, size):
        self.received.append(size)
        self.entered.set()
        await self.release.wait()
        return b"a"

    async def send(self, sock, data):
        self.sent.append(bytes(data))
        self.entered.set()
        await self.release.wait()

    def write(self, data):
        self.writes.append(bytes(data))
        self.outgoing.write(b"cipher")
        return min(2, len(data))

    def read(self, size):
        if not self.incoming.pending:
            raise ssl.SSLWantReadError()
        return self.incoming.read(size)


def test_input_contract_and_closed_stream(run, monkeypatch):
    async def scenario():
        h = Scripted(monkeypatch)
        s = h.stream
        for bad in (0, -1, True, 1.0, None, "1", streams.MAX_READ + 1, 2**50):
            with pytest.raises(ValueError):
                await s.read(bad)
        for bad in ("", 1, None, bytearray(), memoryview(b"x")):
            with pytest.raises(TypeError):
                await s.write_all(bad)
        await s.write_all(b"")
        assert not h.sent and not h.received
        assert await s.read(streams.MAX_READ) == b"a"
        assert h.received == [16384]
        s.close()
        s.close()
        with pytest.raises(RuntimeError):
            await s.read(1)
        with pytest.raises(RuntimeError):
            await s.write_all(b"")
        assert h.closes == 1

    run(scenario)


@pytest.mark.parametrize("tls", [False, True])
def test_large_write_uses_bounded_views_and_yields(run, monkeypatch, tls):
    async def scenario():
        h = Scripted(monkeypatch, tls=tls)
        payload = bytes(range(256)) * 4097
        sizes = []
        checkpoints = []

        def consume(chunk):
            assert isinstance(chunk, memoryview) and chunk.obj is payload
            sizes.append(len(chunk))
            h.outgoing.write(bytes(chunk)[::-1])
            return len(chunk)

        async def send(sock, data):
            if not tls:
                assert isinstance(data, memoryview) and data.obj is payload
            h.sent.append(bytes(data))
            h.loop.call_soon(checkpoints.append, len(h.sent))
            assert len(checkpoints) == len(h.sent) - 1

        h.write = consume
        monkeypatch.setattr(h.loop, "sock_sendall", send)
        await h.stream.write_all(payload)
        recovered = (block[::-1] if tls else block for block in h.sent)
        assert b"".join(recovered) == payload and max(map(len, h.sent)) <= 16384
        if tls:
            assert max(sizes) == 16384 and not h.outgoing.pending
        h.stream.close()

    run(scenario)


def test_tls_partial_consumption_want_read_and_control_flush(run, monkeypatch):
    async def scenario():
        h = Scripted(monkeypatch, tls=True)
        original = h.write
        retry = []

        def write(data):
            if not retry:
                retry.append(data)
                h.outgoing.write(b"control")
                raise ssl.SSLWantReadError()
            if not h.writes:
                assert h.sent == [b"control"] and h.incoming.read() == b"a"
                assert data is retry[0]
            return original(data)

        def read(size):
            h.outgoing.write(b"response")
            return b"x"

        h.write, h.read = write, read
        await h.stream.write_all(b"abcde")
        assert h.writes == [b"abcde", b"cde", b"e"]
        assert await h.stream.read(1) == b"x"
        assert h.sent == [b"control", b"cipher", b"cipher", b"cipher", b"response"]
        assert h.received == [16384] and not h.outgoing.pending
        h.stream.close()

    run(scenario)


@pytest.mark.parametrize("fault", ["zero", "want_write", "full_input", "excess_output", "missing_session"])
def test_tls_cannot_progress_or_downgrade(run, monkeypatch, fault):
    async def scenario():
        h = Scripted(monkeypatch, tls=True)

        def write(data):
            if fault == "excess_output":
                h.outgoing.write(b"x" * 65537)
                return len(data)
            if fault == "zero":
                return 0
            if fault == "full_input":
                raise ssl.SSLWantReadError()
            raise ssl.SSLWantWriteError()

        h.write = write
        if fault == "full_input":
            h.incoming.write(b"x" * 16384)
        if fault == "missing_session":
            h.session = None
        with pytest.raises(TransportFailure, match="tls_error"):
            await h.stream.write_all(b"secret")
        assert not h.sent and not h.received and h.closes == 1

    run(scenario)


@pytest.mark.parametrize("phase", ["read", "write", "ciphertext"])
def test_uncertain_failure_does_not_replay_or_expose_details(run, monkeypatch, phase):
    async def scenario():
        h = Scripted(monkeypatch, tls=phase == "ciphertext")
        h.bad_close = True
        attempts = []

        async def fail(sock, data):
            attempts.append(data)
            raise ConnectionResetError("sensitive endpoint")

        monkeypatch.setattr(h.loop, "sock_sendall", fail)
        monkeypatch.setattr(h.loop, "sock_recv", fail)
        with pytest.raises(TransportFailure) as caught:
            if phase == "read":
                await h.stream.read(7)
            else:
                await h.stream.write_all(b"secret")
        assert str(caught.value) == "connection_error"
        assert caught.value.__context__ is caught.value.__cause__ is None
        assert caught.value.__notes__ == ["Connection cleanup failed."]
        assert len(attempts) == 1
        if phase == "ciphertext":
            assert attempts == [b"cipher"] and h.writes == [b"secret"]
        with pytest.raises(RuntimeError):
            await h.stream.write_all(b"secret")
        h.stream.close()
        assert h.closes == 1

    run(scenario)


@pytest.mark.parametrize("writing", [False, True])
def test_overlap_and_close_leave_active_operation_intact(run, monkeypatch, writing):
    async def scenario():
        h = Scripted(monkeypatch, tls=True)
        h.release.clear()
        s = h.stream
        async with asyncio.TaskGroup() as group:
            active = group.create_task(s.write_all(b"one") if writing else s.read(1))
            await h.entered.wait()
            with pytest.raises(RuntimeError):
                await s.read(1)
            with pytest.raises(RuntimeError):
                await s.write_all(b"two")
            with pytest.raises(RuntimeError):
                s.close()
            assert not h.closes and not active.done()
            h.release.set()
        assert active.result() == (None if writing else b"a")
        assert h.writes == ([b"one", b"e"] if writing else [])
        assert await s.read(1) == b"a"
        s.close()
        assert h.closes == 1

    run(scenario)


@pytest.mark.parametrize("tls", [False, True])
@pytest.mark.parametrize("writing", [False, True])
def test_cancel_pending_io(run, monkeypatch, writing, tls):
    async def scenario():
        h = Scripted(monkeypatch, tls=tls)
        h.bad_close = True
        h.release.clear()
        async with asyncio.TaskGroup() as group:
            job = group.create_task(h.stream.write_all(b"data") if writing else h.stream.read(2))
            await h.entered.wait()
            job.cancel()
            with pytest.raises(asyncio.CancelledError) as caught:
                await job
        assert caught.value.__notes__ == ["Connection cleanup failed."]
        if writing and tls:
            assert h.writes == [b"data"] and h.sent == [b"cipher"]
        assert h.session is h.incoming is h.outgoing is None
        with pytest.raises(RuntimeError):
            await h.stream.read(1)
        h.stream.close()
        assert h.closes == 1

    run(scenario)


@pytest.mark.parametrize("writing", [False, True])
def test_expired_before_socket_or_ssl(run, monkeypatch, writing):
    async def scenario():
        h = Scripted(monkeypatch, tls=True, seconds=-1)
        with pytest.raises(TransportFailure, match="timeout"):
            if writing:
                await h.stream.write_all(b"x")
            else:
                await h.stream.read(1)
        assert not h.writes and not h.sent and not h.received and h.closes == 1

    run(scenario)


@pytest.mark.parametrize("phase", ["read", "write", "tls_control"])
def test_stalled_operation_timeout(run, monkeypatch, phase):
    async def scenario():
        h = Scripted(monkeypatch, tls=phase == "tls_control", seconds=0.08)
        h.release.clear()

        def control(size):
            h.outgoing.write(b"control")
            raise ssl.SSLWantReadError()

        h.read = control
        with pytest.raises(TransportFailure, match="timeout"):
            if phase == "write":
                await h.stream.write_all(b"x")
            else:
                await h.stream.read(2)
        if phase == "tls_control":
            assert h.sent == [b"control"] and not h.received
        assert h.entered.is_set() and h.closes == 1

    run(scenario)


def test_deadline_shared_across_operations_and_earlier_engine_bound(run, monkeypatch):
    async def scenario():
        h = Scripted(monkeypatch, tls=True)
        actual_timeout = asyncio.timeout_at
        deadlines = []

        def observe(when):
            deadlines.append(when)
            return actual_timeout(when)

        monkeypatch.setattr(asyncio, "timeout_at", observe)
        await h.stream.read(1)
        await h.stream.write_all(b"abc")
        assert deadlines == [h.stream._deadline] * 2
        token = engine._deadline.set(h.loop.time() + 0.08)
        try:
            h.release.clear()
            with pytest.raises(TransportFailure, match="timeout"):
                await h.stream.read(1)
            assert deadlines[-1] == engine.current_check_deadline()
        finally:
            engine._deadline.reset(token)
        assert h.closes == 1

    run(scenario)


def test_independent_connection_deadlines(run, monkeypatch):
    async def scenario():
        long = Scripted(monkeypatch, seconds=4)
        short = Scripted(monkeypatch, seconds=0.1)
        gates = {h.sock: h for h in (long, short)}

        async def receive(sock, size):
            owner = gates[sock]
            owner.entered.set()
            await owner.release.wait()
            return b"ok"

        monkeypatch.setattr(long.loop, "sock_recv", receive)
        for h in gates.values():
            h.release.clear()
        async with asyncio.TaskGroup() as group:
            waiting = group.create_task(long.stream.read(2))
            await long.entered.wait()
            with pytest.raises(TransportFailure, match="timeout"):
                await short.stream.read(2)
            assert short.entered.is_set() and short.closes == 1
            assert not waiting.done() and not long.closes
            long.release.set()
        assert waiting.result() == b"ok"
        long.stream.close()

    run(scenario)


def test_partial_socket_send_then_failure_is_terminal(run, monkeypatch):
    async def scenario():
        h = Scripted(monkeypatch)

        async def partial(sock, data):
            h.sent.append(bytes(data[:3]))
            raise BrokenPipeError("private wire detail")

        monkeypatch.setattr(h.loop, "sock_sendall", partial)
        with pytest.raises(TransportFailure, match="connection_error"):
            await h.stream.write_all(b"abcdef")
        assert h.sent == [b"abc"] and h.closes == 1
        with pytest.raises(RuntimeError):
            await h.stream.write_all(b"abcdef")

    run(scenario)
