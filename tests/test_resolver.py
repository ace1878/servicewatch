"""Deterministic DNS probes. No host lookup reaches the OS."""

import asyncio
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from backend.app.security import resolver
from backend.app.security.destination import DNSAnswer, ResolverFailure
from backend.app.security.resolver import SystemResolver
from backend.app.security.url_policy import InvalidURL
from test_adapters import HOST, loop


URL = f"https://{HOST}:8443/probe"
V4 = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 8443))
V6 = (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("2606:4700:4700::1111", 8443, 0, 0))


@pytest.fixture
def dns(loop):
    with patch.object(socket, "getaddrinfo", return_value=[V4]) as lookup:
        yield lookup


@pytest.fixture
def run(loop):
    owners = []

    def create(capacity=None):
        owner = SystemResolver() if capacity is None else SystemResolver(capacity)
        owners.append(owner)
        return owner

    async def bounded(scenario):
        async with asyncio.timeout(8):
            try:
                await scenario(create)
            finally:
                for owner in owners:
                    owner.close()

    yield lambda scenario: loop.run_until_complete(bounded(scenario))
    # Only join controlled test workers after leaving the event loop.
    for owner in owners:
        owner._pool.shutdown(wait=True)
    loop.run_until_complete(asyncio.sleep(0))
    assert all(not owner._pending for owner in owners)


def bound(owner, seconds=4):
    return owner.for_url(URL, deadline=asyncio.get_running_loop().time() + seconds)


def test_exact_lookup_and_hostname_binding(run, dns):
    async def scenario(create):
        for invalid in (0, -1, True, 1.5):
            with pytest.raises(ValueError):
                create(invalid)
        owner = create()
        for raw in ("http://single", "https://name.invalid.", URL + "?", "http://xn--a.invalid"):
            with pytest.raises(InvalidURL):
                owner.for_url(raw, deadline=1.0)
        for other in ("single", HOST.upper(), HOST + ".", "other.invalid", "8.8.8.8"):
            with pytest.raises(ValueError):
                await bound(owner).resolve(other)
        dns.assert_not_called()
        dns.return_value = [V6, V4, V4]
        answer = await bound(owner).resolve(HOST)
        assert answer == DNSAnswer(("8.8.8.8", "8.8.8.8"), ("2606:4700:4700::1111",))
        dns.assert_called_once_with(HOST, 8443, socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP)

    run(scenario)


@pytest.mark.parametrize("bad", [
    [], None, (V4,), [V4, None], [V4, V6[:-1]], [V4, list(V4)],
    [(socket.AF_UNSPEC, *V4[1:])], [(float(socket.AF_INET), *V4[1:])],
    [(V4[0], socket.SOCK_DGRAM, *V4[2:])], [(V4[0], True, *V4[2:])],
    [(*V4[:2], 0, *V4[3:])], [(*V4[:3], "alias.invalid", V4[4])],
    [(*V4[:4], ("8.8.8.8", 80))], [(*V4[:4], ("8.8.8.8", 8443.0))],
    [(*V4[:4], V6[4])], [(*V6[:4], V4[4])], [(*V4[:4], (None, 8443))],
    [(*V6[:4], (*V6[4][:2], 1, 0))], [(*V6[:4], (*V6[4][:2], 0, 2))],
    [(*V6[:4], (*V6[4][:2], 0, False))],
    [(*V4[:4], ("not-an-ip", 8443))], [(*V4[:4], ("::1", 8443))],
    [(*V6[:4], ("2606:4700:4700::1111%3", 8443, 0, 0))],
])
def test_reject_malformed_getaddrinfo(run, dns, bad):
    async def scenario(create):
        dns.return_value = bad
        with pytest.raises(ResolverFailure):
            await bound(create()).resolve(HOST)

    run(scenario)


def test_failures_sanitized_and_capacity_restored(run, dns):
    async def scenario(create):
        owner = create(1)
        marker = "synthetic private detail"
        dns.side_effect = [socket.gaierror(marker), OSError(marker), LookupError(marker), [V6]]
        for error in (ResolverFailure, ResolverFailure, RuntimeError):
            with pytest.raises(error) as caught:
                await bound(owner).resolve(HOST)
            assert marker not in repr(caught.value)
            assert caught.value.__cause__ is caught.value.__context__ is None
        assert await bound(owner).resolve(HOST) == DNSAnswer((), (V6[4][0],))

    run(scenario)


def test_submission_failure_retires_pool_and_returns_slot(run, dns, monkeypatch):
    async def scenario(create):
        owner = create(1)

        def fail(*args):
            raise RuntimeError("private submit failure")

        monkeypatch.setattr(owner._pool, "submit", fail)
        with pytest.raises(RuntimeError, match="Unexpected resolver error"):
            await bound(owner).resolve(HOST)
        assert not owner._pending
        with pytest.raises(RuntimeError, match="closed"):
            bound(owner)
        dns.assert_not_called()

    run(scenario)


def test_four_submissions_survive_waiter_cancellation_and_bursts(run, dns):
    async def scenario(create):
        owner = create()
        loop = asyncio.get_running_loop()
        started = asyncio.Queue()
        gate = threading.Event()

        def block(*args):
            loop.call_soon_threadsafe(started.put_nowait, threading.get_ident())
            assert gate.wait(6)
            return [V4]

        dns.side_effect = block
        with patch.object(owner._pool, "submit", wraps=owner._pool.submit) as submit:
            async with asyncio.TaskGroup() as group:
                try:
                    jobs = [group.create_task(bound(owner).resolve(HOST)) for _ in range(4)]
                    assert len({await started.get() for _ in jobs}) == 4
                    for job in jobs:
                        job.cancel()
                    await asyncio.gather(*jobs, return_exceptions=True)
                    assert all(job.cancelled() for job in jobs)
                    for _ in range(3):
                        burst = [group.create_task(bound(owner).resolve(HOST)) for _ in range(10)]
                        await asyncio.sleep(0)
                        for task in burst:
                            task.cancel()
                        await asyncio.gather(*burst, return_exceptions=True)
                        with pytest.raises(ResolverFailure):
                            await bound(owner, 0.04).resolve(HOST)
                    waiting = group.create_task(bound(owner).resolve(HOST))
                    await asyncio.sleep(0)
                    assert not waiting.done() and submit.call_count == len(owner._pending) == 4
                finally:
                    gate.set()
            assert waiting.result().a == ("8.8.8.8",) and submit.call_count == 5

    run(scenario)


def test_close_wakes_waiters_cancels_queue_and_does_not_join(run, dns, monkeypatch):
    async def scenario(create):
        # Force a queued job without accessing executor internals.
        monkeypatch.setattr(resolver, "ThreadPoolExecutor", lambda **kw: ThreadPoolExecutor(1))
        owner = create(2)
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        gate = threading.Event()
        released = []

        def block(*args):
            loop.call_soon_threadsafe(started.set)
            released.append(gate.wait(5))
            raise socket.gaierror("late failure")

        dns.side_effect = block
        async with asyncio.TaskGroup() as group:
            async def attempt():
                with pytest.raises(RuntimeError):
                    await bound(owner).resolve(HOST)

            try:
                group.create_task(attempt())
                await started.wait()
                group.create_task(attempt())
                group.create_task(attempt())
                await asyncio.sleep(0)
                assert len(owner._pending) == 2
                owner.close()
                owner.close()
                await asyncio.sleep(0)
                assert len(owner._pending) == 1 and not released
            finally:
                gate.set()
        assert dns.call_count == 1

    run(scenario)



def test_worker_finishing_after_owner_loop_exits(caplog):
    gate = threading.Event()
    started = asyncio.Event()
    errors = []

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        loop = runner.get_loop()
        loop.set_exception_handler(lambda _, context: errors.append(context["message"]))

        def block(*args):
            loop.call_soon_threadsafe(started.set)
            assert gate.wait(5)
            raise OSError("late")

        async def scenario():
            owner = SystemResolver(1)
            try:
                async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                    task = group.create_task(bound(owner).resolve(HOST))
                    await started.wait()
                    task.cancel()
                assert task.cancelled()
            finally:
                owner.close()
            return owner

        with patch.object(socket, "getaddrinfo", block):
            try:
                owner = runner.run(scenario())
                runner.close()
                assert loop.is_closed()
            finally:
                gate.set()
    owner._pool.shutdown(wait=True)
    assert not errors and not caplog.records
