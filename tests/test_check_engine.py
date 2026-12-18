import asyncio
import socket
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backend.app.checks.contracts import CheckRequest, ResponseHead, TransportFailure
from backend.app.checks.engine import check_http


URL = "https://example.invalid/synthetic-private-marker"
START = datetime(2026, 1, 1, tzinfo=UTC)


class FakeTransport:
    def __init__(self, status=200, *, raw=None, error=None, wait=False):
        self.status = status
        self.raw = raw if raw is not None else b"HTTP/1.1 200 OK\r\n\r\n"
        self.error = error
        self.wait = wait
        self.entered = asyncio.Event()
        self.cleaned = 0
        self.calls = []

    @asynccontextmanager
    async def get(self, url, *, max_header_bytes, follow_redirects):
        self.calls.append(("GET", url, max_header_bytes, follow_redirects))
        try:
            self.entered.set()
            if self.wait:
                await asyncio.Event().wait()
            if self.error:
                raise self.error
            if len(self.raw) > max_header_bytes:
                raise TransportFailure("header_limit", self.status)
            yield ResponseHead(self.status, len(self.raw))
        finally:
            self.cleaned += 1

    def read_body(self):
        pytest.fail("Unexpected body read")


@pytest.fixture
def run(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected network access")

    # Create asyncio's internal wakeup sockets before blocking application I/O.
    with asyncio.Runner() as runner:
        loop = runner.get_loop()
        with monkeypatch.context() as guard:
            for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "create_connection"):
                guard.setattr(socket, name, forbidden)
            for name in ("connect", "connect_ex", "sendto"):
                guard.setattr(socket.socket, name, forbidden)
            yield runner.run
            assert not asyncio.all_tasks(loop)


@pytest.mark.parametrize("status", [100, 199, 200, 204, 299, 300, 301, 302, 404, 500, 599])
def test_one_get_and_http_outcome(run, status):
    transport = FakeTransport(status)
    outcome = run(check_http(CheckRequest(URL), transport))
    assert transport.calls == [("GET", URL, 32768, False)]
    assert transport.cleaned == 1
    assert outcome.http_status == status
    assert 0 <= outcome.response_time_ms <= outcome.elapsed_ms
    expected = ("success", None) if 200 <= status < 300 else ("failure", "http_status")
    assert (outcome.result, outcome.failure_reason) == expected


@pytest.mark.parametrize("status", [99, 600, None, 200.0, True, "200"])
def test_invalid_status_is_not_a_check_failure(run, status):
    transport = FakeTransport(status)
    with pytest.raises(ValueError, match="HTTP status"):
        run(check_http(CheckRequest(URL), transport))
    assert transport.cleaned == 1


@pytest.mark.parametrize("reason,status", [
    ("dns_error", None), ("connection_error", None), ("tls_error", None),
    ("timeout", None), ("timeout", 200), ("header_limit", None), ("header_limit", 503),
])
def test_expected_failure(run, reason, status):
    transport = FakeTransport(error=TransportFailure(reason, status))
    outcome = run(check_http(CheckRequest(URL), transport, clock_ns=iter([0, 5_900_000]).__next__))
    assert (outcome.result, outcome.failure_reason) == ("failure", reason)
    assert (outcome.http_status, outcome.response_time_ms, outcome.elapsed_ms) == (status, None, 5)
    assert transport.cleaned == 1 and len(transport.calls) == 1


@pytest.mark.parametrize("error", [RuntimeError("connection failed"), TimeoutError("internal timer")])
def test_unclassified_errors_escape(run, error):
    transport = FakeTransport(error=error)
    with pytest.raises(type(error)) as caught:
        run(check_http(CheckRequest(URL), transport))
    assert caught.value is error and transport.cleaned == 1


@pytest.mark.parametrize("size,status", [(32767, 200), (32768, 200), (32769, 200), (32769, None)])
def test_raw_header_boundary_includes_duplicate_fields(run, size, status):
    prefix = b"HTTP/1.1 200 OK\r\nX-Test: first\r\nX-Test: " if status else b"HTTP/1.1 "
    suffix = b"\r\n\r\n" if status else b""
    raw = prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix
    transport = FakeTransport(status, raw=raw)
    outcome = run(check_http(CheckRequest(URL), transport))
    assert outcome.http_status == status
    if size > 32768:
        assert outcome.failure_reason == "header_limit" and outcome.response_time_ms is None
    else:
        assert outcome.result == "success" and outcome.response_time_ms is not None
    assert transport.cleaned == 1


def test_transport_contract_and_defensive_limit(run):
    class Broken:
        @asynccontextmanager
        async def get(self, url, *, max_header_bytes, follow_redirects):
            assert max_header_bytes == 64
            yield self.value

    transport = Broken()
    request = CheckRequest(URL, max_header_bytes=64)
    transport.value = object()
    with pytest.raises(TypeError, match="ResponseHead"):
        run(check_http(request, transport))
    transport.value = ResponseHead(200, 65)
    outcome = run(check_http(request, transport))
    assert (outcome.failure_reason, outcome.http_status, outcome.response_time_ms) == ("header_limit", 200, None)


def test_request_validation_and_no_fallback():
    request = CheckRequest(URL)
    assert request.timeout_seconds == 5 and request.max_header_bytes == 32768
    with pytest.raises(TypeError):
        check_http(request)
    for bad in (0, -1, True, "5", None, float("nan"), float("inf"), 2**31):
        with pytest.raises(ValueError):
            replace(request, timeout_seconds=bad)
    for bad in (0, -1, 1.5, True, "1"):
        with pytest.raises(ValueError):
            replace(request, max_header_bytes=bad)
    for bad in (None, "", "  ", "a\x00b"):
        with pytest.raises(ValueError):
            replace(request, url=bad)


def test_outcome_is_immutable_and_rejects_inconsistent_fields(run):
    good = run(check_http(CheckRequest(URL), FakeTransport(204)))
    with pytest.raises(FrozenInstanceError):
        good.http_status = 500
    for changes in (
        dict(http_status=300), dict(failure_reason="http_status"), dict(response_time_ms=None),
        dict(response_time_ms=-1), dict(response_time_ms=good.elapsed_ms + 1), dict(elapsed_ms=-1),
        dict(completed_at=good.started_at - timedelta(seconds=1)), dict(started_at=START.replace(tzinfo=None)),
        dict(failure_reason="timeout"), dict(failure_reason="dns_error", response_time_ms=None),
    ):
        with pytest.raises(ValueError):
            replace(good, **changes)
    for reason, status in (("dns_error", 204), ("timeout", 600), ("other", None)):
        with pytest.raises(ValueError):
            TransportFailure(reason, status)
    with pytest.raises(ValueError):
        ResponseHead(200, -1)


@pytest.mark.parametrize("jump", [-1, 1])
def test_monotonic_timing_excludes_cleanup_from_response(run, jump):
    ticks = [10_000_000]
    wall_end = START + timedelta(days=jump)

    class Timed:
        @asynccontextmanager
        async def get(self, url, **options):
            ticks[0] += 2_999_999
            yield ResponseHead(204, 30)
            ticks[0] += 2_000_001

    outcome = run(check_http(
        CheckRequest(URL), Timed(), clock_ns=lambda: ticks[0], utc_now=iter([START, wall_end]).__next__,
    ))
    assert (outcome.response_time_ms, outcome.elapsed_ms) == (2, 5)
    assert outcome.started_at == START and outcome.completed_at == max(START, wall_end)
    assert outcome.started_at.tzinfo is outcome.completed_at.tzinfo is UTC


def test_deadline_cancels_blocked_transport_and_cleans_up(run):
    transport = FakeTransport(wait=True)

    async def scenario():
        async with asyncio.timeout(2):
            return await check_http(CheckRequest(URL, timeout_seconds=0.02), transport)

    outcome = run(scenario())
    assert (outcome.failure_reason, outcome.http_status, outcome.response_time_ms) == ("timeout", None, None)
    assert transport.entered.is_set() and transport.cleaned == 1 and len(transport.calls) == 1


def test_late_response_never_succeeds_even_without_event_loop_yield(run):
    transport = FakeTransport()
    ticks = iter([0, 5_000_000_000, 5_000_000_001])
    outcome = run(check_http(CheckRequest(URL), transport, clock_ns=ticks.__next__))
    assert outcome.failure_reason == "timeout" and outcome.response_time_ms is None
    assert outcome.elapsed_ms == 5000 and transport.cleaned == 1


@pytest.mark.parametrize("late_entry", [False, True])
def test_expiry_during_cleanup_or_suppressed_deadline_cannot_return_success(run, late_entry):
    cleaned = []

    class Slow:
        @asynccontextmanager
        async def get(self, url, **options):
            try:
                if late_entry:
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        pass  # Deliberately violate the transport contract.
                yield ResponseHead(204, 32)
                if not late_entry:
                    await asyncio.Event().wait()
            finally:
                cleaned.append(url)

    async def scenario():
        async with asyncio.timeout(2):
            return await check_http(CheckRequest(URL, timeout_seconds=0.02), Slow())

    outcome = run(scenario())
    assert cleaned == [URL]
    assert (outcome.failure_reason, outcome.http_status, outcome.response_time_ms) == ("timeout", 204, None)


def test_external_cancellation_propagates_and_other_check_is_independent(run):
    blocked, ready = FakeTransport(wait=True), FakeTransport(204)

    async def scenario():
        async with asyncio.timeout(2):
            task = asyncio.create_task(check_http(CheckRequest(URL), blocked))
            await blocked.entered.wait()
            try:
                assert (await check_http(CheckRequest(URL), ready)).result == "success"
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert task.cancelled()

    run(scenario())
    assert blocked.cleaned == ready.cleaned == 1


def test_no_response_content_or_secrets_in_result_or_logs(run, caplog, capsys):
    request = CheckRequest(URL)
    transport = FakeTransport(raw=b"HTTP/1.1 200 OK\r\nX-Test: synthetic-private-marker\r\n\r\n")
    outcome = run(check_http(request, transport))
    assert set(asdict(outcome)) == {
        "result", "failure_reason", "http_status", "response_time_ms", "elapsed_ms", "started_at", "completed_at",
    }
    assert "synthetic-private-marker" not in repr((request, outcome, capsys.readouterr(), caplog.text))


def test_import_is_network_and_database_free():
    code = """
import sys
def guard(event, args):
    if event.startswith("socket."):
        raise AssertionError(event)
sys.addaudithook(guard)
import backend.app.checks.engine
assert not {"sqlalchemy", "httpx2", "backend.app.database", "backend.app.main"} & sys.modules.keys()
"""
    subprocess.run(
        [sys.executable, "-B", "-W", "error", "-c", code],
        cwd=Path(__file__).resolve().parents[1], check=True, timeout=10,
    )
