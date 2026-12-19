import asyncio
import socket
import subprocess
import sys
from dataclasses import FrozenInstanceError
from ipaddress import ip_address
from pathlib import Path

import pytest

from backend.app.security.destination import (
    DNSAnswer, ResolutionFailed, ResolverFailure, UnapprovedOrigin, validate_destination,
)
from backend.app.security.ip_policy import ForbiddenAddress, require_public
from backend.app.security.url_policy import MAX_URL_BYTES, InvalidURL, parse_target


HOST = "monitor.example.invalid"
URL = f"https://{HOST}/health"
APPROVED = frozenset({("https", HOST, 443)})
V4 = "8.8.8.8"
V6 = "2606:4700:4700::1111"


class FakeResolver:
    def __init__(self, *answers):
        self.answers = iter(answers)
        self.calls = []

    async def resolve(self, hostname):
        self.calls.append(hostname)
        answer = next(self.answers)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture(autouse=True)
def run(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected DNS or network operation")

    # Windows creates wakeup sockets while initializing the event loop.
    with asyncio.Runner() as runner:
        loop = runner.get_loop()
        with monkeypatch.context() as guard:
            for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "create_connection"):
                guard.setattr(socket, name, forbidden)
            for name in ("connect", "connect_ex", "sendto"):
                guard.setattr(socket.socket, name, forbidden)
            for name in ("getaddrinfo", "create_connection", "create_datagram_endpoint"):
                guard.setattr(loop, name, forbidden)
            yield runner.run
            assert not asyncio.all_tasks(loop)


def test_import_has_no_network_or_application_dependencies():
    code = """
import sys
def guard(event, args):
    if event.startswith("socket."):
        raise AssertionError(event)
sys.addaudithook(guard)
import backend.app.security.destination
assert not {"fastapi", "sqlalchemy", "httpx2", "backend.app.main", "backend.app.database",
            "backend.app.models", "backend.app.checks.engine"} & sys.modules.keys()
"""
    subprocess.run(
        [sys.executable, "-B", "-W", "error", "-c", code], check=True,
        cwd=Path(__file__).resolve().parents[1], timeout=10,
    )


def test_origin_and_path_are_separate_and_immutable():
    path = "/health/%7euser/%E2%9C%93/상태"
    target = parse_target("HtTpS://Monitor.Example.INVALID:443" + path)
    assert target.origin == ("https", HOST, 443) == parse_target(URL).origin
    assert target.path == path
    assert parse_target("http://" + HOST).path == "/"
    assert parse_target("http://" + HOST).origin == parse_target("HTTP://" + HOST + ":80").origin
    with pytest.raises(FrozenInstanceError):
        target.host = "other.invalid"


def test_storage_byte_boundary():
    from backend.app.models import MAX_URL_BYTES as storage_limit

    assert MAX_URL_BYTES == storage_limit == 2048
    exact = URL + "가" + "a" * (2048 - len(URL) - 3)
    assert len(exact.encode()) == 2048
    assert parse_target(exact).path.endswith("가" + "a" * (2048 - len(URL) - 3))
    with pytest.raises(InvalidURL):
        parse_target(exact + "a")


def test_dns_label_and_name_length_boundaries():
    name = ".".join(["a" * 63] * 3 + ["b" * 61])
    assert len(name) == 253 and parse_target("https://" + name).host == name
    for host in (name + "c", "a" * 64 + ".invalid"):
        with pytest.raises(InvalidURL):
            parse_target("https://" + host)


@pytest.mark.parametrize("group", [
    (None, b"https://test.invalid", "", "/health", "//test.invalid", "test.invalid", "https:/a.b"),
    ("file://a.b", "ftp://a.b", "https://", "http:///path", "http://:80", "https:////test.invalid"),
    (URL + "?", URL + "?q=1", URL + "#", URL + "#part", "https://user@a.b", "https://@a.b"),
    (" " + URL, URL + " ", URL + "\t", URL + "\r\n", URL + "\0", URL + "\x7f", URL + "\ud800"),
    ("https://a.\nb", "https://a.\tb", "https://a.b\\@c.d", URL + "\\x", URL + "/a b"),
    ("https://a%2eb.invalid", "https://a.b%40c.d", "https://a.b%3a80", "https://a.b%2fc.d"),
    (URL + "%", URL + "%3", URL + "%zz", URL + "%FF", URL + "%C0%AF", URL + "%00", URL + "%0d%0a"),
    (URL + "%2F", URL + "%5c", URL + "%3f", URL + "%23", URL + "%252f", "https://a.b//c.d"),
], ids=["relative", "authority", "user-query-fragment", "controls", "parser", "host-escape", "bad-escape", "delimiter"])
def test_invalid_input_never_reaches_dns(run, group):
    resolver = FakeResolver()
    for raw in group:
        with pytest.raises(InvalidURL):
            run(validate_destination(raw, approved=APPROVED, resolver=resolver))
    assert not resolver.calls


@pytest.mark.parametrize("hosts", [
    ("localhost", ".a.b", "a..b", "a.b.", "-a.b", "a-.b", "a_b.c", "*.invalid"),
    ("한글.invalid", "a。invalid", "a.b：80", "xn--bcher-kva.invalid", "K.invalid"),
    ("127.1", "127.0.1", "2130706433", "0177.0.0.1", "127.000.0.1", "127.00.0.01", "256.0.0.1"),
    ("0x7f000001", "0X7F.0.0.1", "0x7f.0x1", "1.2.3.0x", "1.2.3.0x10", "abc.123"),
    ("::1", "[::1", "::1]", "[::1]extra", "[a.b]", "[1.2.3.4]", "[:::]", "[fe80::1%eth0]", "[::1%25lo]"),
], ids=["labels", "unicode-idna", "numeric", "hex", "brackets-and-scopes"])
def test_invalid_host_cannot_fall_back_to_dns(hosts):
    for host in hosts:
        with pytest.raises(InvalidURL):
            parse_target("https://" + host)


def test_ports_use_unambiguous_ascii_decimal():
    for port in ("", "0", "-1", "+80", "080", "65536", "1.0", "8:0", "１２", "https"):
        with pytest.raises(InvalidURL):
            parse_target(f"https://{HOST}:{port}")
    for port in (1, 65535):
        assert parse_target(f"https://{HOST}:{port}").port == port


def test_exact_approval_required_before_resolving(run):
    resolver = FakeResolver(DNSAnswer((V4,), ()))
    with pytest.raises(UnapprovedOrigin):
        run(validate_destination(URL, resolver=resolver))
    for raw in ("http://" + HOST, "https://" + HOST + ":8443", "https://sub." + HOST,
                "https://other.invalid", "https://" + HOST + ".example.invalid", "https://fake" + HOST):
        with pytest.raises(UnapprovedOrigin):
            run(validate_destination(raw, approved=APPROVED, resolver=resolver))
    for host, port in (("*.example.invalid", 1), (HOST, True), (HOST, 1.0)):
        with pytest.raises(UnapprovedOrigin):
            run(validate_destination("https://" + HOST + ":1", approved=frozenset({("https", host, port)}),
                                     resolver=resolver))
    assert not resolver.calls
    target = run(validate_destination(
        "HTTPS://Monitor.Example.INVALID:8443/health", approved=frozenset({("https", HOST, 8443)}),
        resolver=resolver,
    ))
    assert target.target.port == 8443 and resolver.calls == [HOST]


@pytest.mark.parametrize("addresses", [
    ("0.0.0.0", "0.1.2.3", "10.0.0.1", "172.16.0.1", "192.168.0.1", "127.0.0.1", "169.254.169.254"),
    ("100.64.0.0", "100.100.100.200", "168.63.129.16", "224.0.0.1", "240.0.0.1", "255.255.255.255"),
    ("192.0.2.1", "198.51.100.1", "203.0.113.1", "198.18.0.1", "192.0.0.9", "192.88.99.1"),
    ("::", "::1", "fc00::1", "fd00:ec2::254", "fe80::1", "ff02::1", "fec0::1", V6 + "%eth0"),
    ("2001:db8::1", "2001:2::1", "3fff::1", "3ffe::1", "100::1", "2001:1::1"),
    ("::ffff:127.0.0.1", "::ffff:8.8.8.8", "2002:808:808::1", "2001::1", "64:ff9b::808:808",
     "64:ff9b:1::1", "2606:4700::5efe:808:808", "2606:4700::200:5efe:808:808"),
], ids=["local-v4", "special-v4", "documentation-v4", "local-v6", "special-v6", "transition"])
def test_forbidden_addresses(addresses):
    for address in addresses:
        with pytest.raises(ForbiddenAddress):
            require_public(ip_address(address))


def test_literals_skip_dns_but_still_need_approval_and_ip_checks(run):
    resolver = FakeResolver()
    for host, expected in [(V4, V4), ("[2606:4700:4700:0:0:0:0:1111]", V6)]:
        raw = "https://" + host
        with pytest.raises(UnapprovedOrigin):
            run(validate_destination(raw, resolver=resolver))
        dest = run(validate_destination(raw, approved=frozenset({("https", expected, 443)}), resolver=resolver))
        assert dest.addresses == (ip_address(expected),) == (dest.target.host,)
    for host in ("127.0.0.1", "[::1]", "[::ffff:8.8.8.8]", "[64:ff9b::1]"):
        raw = "http://" + host
        with pytest.raises(ForbiddenAddress):
            run(validate_destination(raw, approved=frozenset({parse_target(raw).origin}), resolver=resolver))
    assert not resolver.calls


def test_complete_answer_order_deduplication_and_snapshot(run):
    resolver = FakeResolver(
        DNSAnswer((V4,), ()), DNSAnswer((), (V6,)), DNSAnswer((V4, "1.1.1.1"), ()),
        DNSAnswer((V4, "1.1.1.1", V4), (V6, ip_address(V6).exploded)),
    )
    for expected in ((V4,), (V6,), (V4, "1.1.1.1"), (V4, "1.1.1.1", V6)):
        dest = run(validate_destination(URL, approved=APPROVED, resolver=resolver))
        assert dest.addresses == tuple(map(ip_address, expected))
        assert dest.target.host == HOST and dest.target.path == "/health"
    assert resolver.calls == [HOST] * 4
    with pytest.raises(FrozenInstanceError):
        dest.addresses = ()


def test_mixed_answers_fail_as_a_whole_and_approvals_are_not_cached(run):
    resolver = FakeResolver(
        DNSAnswer((V4,), ()), DNSAnswer((V4, "10.0.0.1"), ()), DNSAnswer(("10.0.0.1", V4), ()),
        DNSAnswer(("127.0.0.1",), (V6,)), DNSAnswer((V4,), (V6, "::1")), DNSAnswer((), (V6 + "%1",)),
    )
    first = run(validate_destination(URL, approved=APPROVED, resolver=resolver))
    for _ in range(5):
        with pytest.raises(ForbiddenAddress):
            run(validate_destination(URL, approved=APPROVED, resolver=resolver))
    assert resolver.calls == [HOST] * 6 and first.addresses == (ip_address(V4),)


def test_incomplete_empty_or_malformed_dns_answers_fail_closed(run):
    for answer in (None, [V4], DNSAnswer((), ()), DNSAnswer((V4,), None), DNSAnswer(None, (V6,)),
                   DNSAnswer(V4, ()), DNSAnswer((V4, 1), ()), DNSAnswer((V6,), ()), DNSAnswer((), (V4,)),
                   DNSAnswer(("001.1.1.1",), ()), DNSAnswer((V4, "invalid"), (V6,))):
        with pytest.raises(ResolutionFailed):
            run(validate_destination(URL, approved=APPROVED, resolver=FakeResolver(answer)))
    with pytest.raises(ResolutionFailed):
        run(validate_destination(URL, approved=APPROVED))


def test_safe_errors_and_repr(run, caplog, capsys):
    marker = "synthetic-private-marker"
    raw = "https://user:" + marker + "@" + HOST
    evidence = []
    # Also exercise parser exceptions whose original messages can contain input.
    for value in (raw, URL + marker + "%FF", "https://" + marker + ".123", URL + marker + "\ud800"):
        with pytest.raises(InvalidURL) as bad:
            parse_target(value)
        assert bad.value.__context__ is bad.value.__cause__ is None
        evidence.append(bad.value)
    answer = DNSAnswer((V4,), ())
    dest = run(validate_destination(URL + marker, approved=APPROVED, resolver=FakeResolver(answer)))
    evidence.extend((dest, dest.target, answer))
    for response, error in (
        (ResolverFailure("NXDOMAIN " + marker), ResolutionFailed),
        (ResolverFailure("SERVFAIL " + marker), ResolutionFailed),
        (TimeoutError(marker), ResolutionFailed),
        (RuntimeError(marker), RuntimeError),
        (DNSAnswer((marker,), ()), ResolutionFailed),
        (DNSAnswer(("10.0.0.1",), ()), ForbiddenAddress),
    ):
        with pytest.raises(error) as caught:
            run(validate_destination(URL + marker, approved=APPROVED, resolver=FakeResolver(response)))
        assert caught.value.__context__ is caught.value.__cause__ is None
        evidence.append(caught.value)
    output = repr((evidence, caplog.text, capsys.readouterr()))
    for value in (marker, HOST, V4, "10.0.0.1"):
        assert value not in output


def test_resolver_cancellation_propagates_after_cleanup(run):
    entered, cleaned = asyncio.Event(), asyncio.Event()

    class Waiting:
        async def resolve(self, hostname):
            try:
                entered.set()
                await asyncio.Event().wait()
            finally:
                cleaned.set()

    async def cancel():
        async with asyncio.timeout(2):
            task = asyncio.create_task(validate_destination(URL, approved=APPROVED, resolver=Waiting()))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert task.cancelled() and cleaned.is_set()

    run(cancel())
