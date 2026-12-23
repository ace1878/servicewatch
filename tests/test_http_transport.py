"""One-shot HTTP exchanges. Only the final test permits a loopback dial."""

import asyncio
from dataclasses import replace

import pytest

from backend.app.checks import adapters, engine, http_transport as http, streams
from backend.app.checks.contracts import ResponseHead, TransportFailure
from backend.app.security.destination import Destination
from backend.app.security.url_policy import parse_target
from test_adapters import HOST, V4, V6, allow_listener, loop, run
from test_streams import PIN, V13, contexts


DEST = Destination(parse_target(f"https://{HOST}/"), (V4,))
OK = b"HTTP/1.1 200 OK\r\n"
INFO = b"HTTP/1.1 103 Early Hints\r\nHint: interim\r\n\r\n"


class Script:
    def __init__(self, monkeypatch, *chunks):
        self.chunks = list(chunks)
        self.opens = []
        self.writes = []
        self.limits = []
        self.closes = 0
        self.stall = None
        self.entered = asyncio.Event()
        self.bad_close = False
        monkeypatch.setattr(http, "open_stream", self.open)

    async def open(self, destination, address, *, deadline):
        self.opens.append((destination, address, deadline))
        return self

    async def write_all(self, data):
        self.writes.append(data)
        if self.stall == "write":
            self.entered.set()
            await asyncio.Future()

    async def read(self, limit):
        assert 1 <= limit <= 4096
        self.limits.append(limit)
        if self.stall == "read" and not self.chunks:
            self.entered.set()
            await asyncio.Future()
        data = self.chunks.pop(0)
        if len(data) > limit:
            self.chunks.insert(0, data[limit:])
        return data[:limit]

    def close(self):
        self.closes += 1
        if self.bad_close:
            raise OSError("private diagnostic")


async def exchange(dest=DEST, **kwargs):
    kwargs.setdefault("deadline", asyncio.get_running_loop().time() + 5)
    return await http.get_response_head(dest, dest.addresses[0], **kwargs)


@pytest.mark.parametrize("url,authority,path", [
    ("HTTP://Monitor.Example.Invalid", HOST, "/"),
    (f"https://{HOST}:443/%7e/%e2%9c%93/가", HOST, "/%7e/%e2%9c%93/%EA%B0%80"),
    (f"http://{HOST}:8080/a//b;v=1&x", f"{HOST}:8080", "/a//b;v=1&x"),
    (f"http://{V4}:80", str(V4), "/"),
    (f"https://[{V6}]", f"[{V6}]", "/"),
    (f"https://[{V6}]:8443/", f"[{V6}]:8443", "/"),
])
def test_one_origin_get_and_no_redirect(run, monkeypatch, url, authority, path):
    target = parse_target(url)
    pin = V4 if isinstance(target.host, str) else target.host
    dest = Destination(target, (pin,))
    script = Script(monkeypatch, b"HTTP/1.1 302 Found\r\nLocation: /next\r\n\r\n")
    head = run(exchange(dest))
    assert head.status == 302 and head.headers == ((b"Location", b"/next"),)
    assert len(script.opens) == script.closes == 1 and script.opens[0][:2] == (dest, pin)
    assert script.writes == [
        f"GET {path} HTTP/1.1\r\nHost: {authority}\r\nConnection: close\r\n\r\n".encode()
    ]


def test_reject_inconsistent_snapshots_and_limits_before_open(run, monkeypatch):
    script = Script(monkeypatch)
    for key, values in {
        "path": ["/?", "/?a=%7e", "/#part", "//evil.invalid", "/\0", "/\x1f", "/\x7f",
                 "/ bad", "/a\\b", "/%0a", "/%2f", "/%ZZ", "/\r\nX: bad", "relative"],
        "host": ["a@b.invalid", HOST + ":80", "a.invalid\r\nX: bad", "[::1]", "xn--a.invalid"],
        "port": [True, "443", 65536],
    }.items():
        for value in values:
            forged = replace(DEST.target, **{key: value})
            with pytest.raises(ValueError):
                run(exchange(Destination(forged, (V4,))))
    for value in (True, 1.5, 0, -1, 32769):
        with pytest.raises(ValueError):
            run(exchange(max_header_bytes=value))
    with pytest.raises(ValueError):
        run(http.get_response_head(DEST, V6, deadline=1.0))
    assert not script.opens


def test_every_fragment_boundary_and_coalesced_body(run, monkeypatch):
    raw = INFO + b"HTTP/1.0 599 \r\nX:\t A  B \t\r\nx:\xff\x80\r\nFoo:\t\r\n\r\n"
    expected = ((b"X", b"A  B"), (b"x", b"\xff\x80"), (b"Foo", b""))
    splits = [[raw[:i], raw[i:]] for i in range(1, len(raw))]
    splits.append([bytes([b]) for b in raw])
    splits.append([raw + b"\ninvalid body\r\nX: garbage"])
    for chunks in splits:
        script = Script(monkeypatch, *chunks)
        head = run(exchange())
        assert isinstance(head, ResponseHead)
        assert (head.status, head.header_bytes, head.headers) == (599, len(raw), expected)
        assert "A  B" not in repr(head)
        assert not script.chunks and script.closes == 1


def test_framing_metadata_is_opaque_and_no_body_read(run, monkeypatch):
    raw = (b"HTTP/1.1 404 Not Found\r\nContent-Length: 3\r\ncontent-length: wrong\r\n"
           b"Transfer-Encoding: chunked\r\n\r\n")
    script = Script(monkeypatch, raw, b"unused")
    head = run(exchange())
    assert head.status == 404
    assert head.headers == ((b"Content-Length", b"3"), (b"content-length", b"wrong"),
                            (b"Transfer-Encoding", b"chunked"))
    assert script.chunks == [b"unused"] and script.closes == 1


@pytest.mark.parametrize("raw", [
    b"", b"HTTP/1.1 200", OK, OK + b"X: yes\r", INFO,
    b"HTTP/2.0 200 OK\r\n\r\n", b"HTTP/1.1 101 Switching Protocols\r\n\r\n",
    b"HTTP/1.1\t200 OK\r\n\r\n", b"HTTP/1.1 200\r\n\r\n", b"HTTP/1.1 200 private\0\r\n\r\n",
    b"HTTP/1.0 200 OK\n\n", OK + b"X:a\rY:b\r\n\r\n", OK + b"X:a\n\r\n",
    OK + b" folded: value\r\n\r\n", INFO.replace(b"Hint", b"Bad Name") + OK + b"\r\n",
])
def test_malformed_or_incomplete_response(run, monkeypatch, raw):
    script = Script(monkeypatch, raw, b"")
    with pytest.raises(http.HTTPProtocolError) as caught:
        run(exchange())
    assert str(caught.value) == "connection_error" and caught.value.status is None
    assert script.closes == len(script.writes) == 1


def test_exact_status_and_field_grammar(run, monkeypatch):
    for code in (b"099", b"600", b"0200", b"20", b"+20", b"2x0", b" 200"):
        Script(monkeypatch, b"HTTP/1.1 " + code + b" OK\r\n\r\n")
        with pytest.raises(http.HTTPProtocolError):
            run(exchange())
    for line in (b":x", b"X :y", b"X\t:y", b"x", b"\ty", b"\xff:y", b"X/Y:z",
                 b"X:\x7f", b"X:\0", b"X:\x1f", b"X:\x0b"):
        Script(monkeypatch, OK + b"A: value\r\n" + line + b"\r\n\r\n")
        with pytest.raises(http.HTTPProtocolError):
            run(exchange())
    Script(monkeypatch, OK + b"!#$%&'*+-.^_\x60|~09Az: yes\r\n\r\n")
    assert run(exchange()).headers[0][1] == b"yes"


def test_line_and_cumulative_limits(run, monkeypatch):
    def field(n):
        return b"X:" + b"a" * (n - 4) + b"\r\n"

    def status(n):
        return b"HTTP/1.1 200 " + b"x" * (n - 15) + b"\r\n"

    def total(n):
        prefix = INFO + OK + field(8192) * 3
        return prefix + field(n - len(prefix) - 2) + b"\r\n"

    for exact, over in (
        (status(4096) + b"\r\n", status(4097) + b"\r\n"),
        (OK + field(8192) + b"\r\n", OK + field(8193) + b"\r\n"),
        (total(32768), total(32769)),
        (INFO * 5 + OK + b"\r\n", INFO * 6 + OK + b"\r\n"),
        (INFO + OK + field(5) * 99 + b"\r\n", INFO + OK + field(5) * 100 + b"\r\n"),
    ):
        Script(monkeypatch, exact)
        assert run(exchange()).header_bytes == len(exact)
        script = Script(monkeypatch, over)
        with pytest.raises(TransportFailure, match="header_limit"):
            run(exchange())
        assert script.closes == 1

    script = Script(monkeypatch, OK + b"\r\nbody")
    with pytest.raises(TransportFailure, match="header_limit") as caught:
        run(exchange(max_header_bytes=len(OK) + 1))
    assert caught.value.status == 200 and script.chunks == [b"\nbody"]


@pytest.mark.parametrize("phase", ["write", "read"])
def test_timeout_and_external_cancel(run, monkeypatch, phase):
    async def scenario():
        loop = asyncio.get_running_loop()
        script = Script(monkeypatch, INFO)
        script.stall = phase
        earlier = loop.time() + 0.1
        token = engine._deadline.set(earlier)
        try:
            with pytest.raises(TransportFailure, match="timeout"):
                await exchange()
        finally:
            engine._deadline.reset(token)
        assert script.opens == [(DEST, V4, earlier)]
        assert script.entered.is_set() and script.closes == 1
        assert len(script.writes) == 1 and len(script.limits) == (2 if phase == "read" else 0)

        script = Script(monkeypatch, INFO)
        script.stall = phase
        script.bad_close = True
        async with asyncio.timeout(2), asyncio.TaskGroup() as group:
            task = group.create_task(exchange())
            await script.entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as caught:
                await task
        assert caught.value.__notes__ == ["Stream cleanup failed."]
        assert script.closes == 1 and len(script.writes) == 1

    run(scenario())


def test_expired_deadline_and_cleanup_failure(run, monkeypatch):
    script = Script(monkeypatch, b"private response\r\n")
    script.bad_close = True
    with pytest.raises(TransportFailure, match="timeout"):
        run(exchange(deadline=0.0))
    assert not script.opens
    with pytest.raises(http.HTTPProtocolError) as caught:
        run(exchange())
    assert caught.value.__context__ is None
    assert caught.value.__notes__ == ["Stream cleanup failed."]
    assert script.closes == 1

    async def fail(data):
        raise RuntimeError("unexpected")

    script.write_all = fail
    with pytest.raises(RuntimeError, match="unexpected"):
        run(exchange())
    assert script.closes == 2


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_real_stream_exchange(run, monkeypatch, scheme):
    allow_listener(monkeypatch, PIN)

    async def scenario():
        loop = asyncio.get_running_loop()
        accepted = loop.create_future()
        server_context = None
        if scheme == "https":
            client, server_context = contexts(V13)
            monkeypatch.setattr(adapters, "_client_context", lambda: client)
        server = await asyncio.start_server(
            lambda r, w: accepted.set_result((r, w)), str(PIN), 0, ssl=server_context,
        )
        port = server.sockets[0].getsockname()[1]
        sockets, wire = [], []
        send = loop.sock_sendall
        read = streams._Stream.read
        received = asyncio.Queue()

        async def connect(sock, endpoint):
            assert not sockets and endpoint == (str(PIN), port)
            sockets.append(sock)
            await type(loop).sock_connect(loop, sock, endpoint)

        async def observe(sock, data):
            wire.append(bytes(data))
            await send(sock, data)

        async def observe_read(stream, limit):
            data = await read(stream, limit)
            received.put_nowait(data)
            return data

        monkeypatch.setattr(streams._Stream, "read", observe_read)
        monkeypatch.setattr(loop, "sock_connect", connect)
        monkeypatch.setattr(loop, "sock_sendall", observe)
        dest = Destination(parse_target(f"{scheme}://{HOST}:{port}/probe"), (PIN,))
        expected = f"GET /probe HTTP/1.1\r\nHost: {HOST}:{port}\r\nConnection: close\r\n\r\n".encode()
        writer = None
        try:
            async with asyncio.timeout(8), asyncio.TaskGroup() as group:
                job = group.create_task(exchange(dest))
                reader, writer = await accepted
                assert await reader.readuntil(b"\r\n\r\n") == expected
                assert (writer.get_extra_info("ssl_object") is not None) == (scheme == "https")
                assert (b"GET /probe" in b"".join(wire)) == (scheme == "http")
                for part in (INFO + b"HTTP/1.1 204 \r", b"\nX: value\r\n\r", b"\n"):
                    writer.write(part)
                    await writer.drain()
                    # Synchronize at the application layer even if TCP coalesces writes.
                    seen = b""
                    while len(seen) < len(part):
                        seen += await received.get()
                    assert seen == part
                head = await job
                assert head.status == 204 and head.headers == ((b"X", b"value"),)
                assert sockets[0].fileno() == -1
        finally:
            if writer:
                writer.close()
            server.close()
            server.abort_clients()
            await server.wait_closed()

    run(scenario())
