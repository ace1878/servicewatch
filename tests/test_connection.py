import asyncio
import socket
from contextlib import asynccontextmanager
from dataclasses import FrozenInstanceError, replace
from ipaddress import ip_address

import pytest

from backend.app.checks.connection import PeerVerificationError, open_pinned
from backend.app.checks.contracts import CheckRequest, ResponseHead, TransportFailure
from backend.app.checks.engine import check_http, current_check_deadline
from backend.app.security.destination import DNSAnswer, validate_destination


HOST = "monitor.example.invalid"
V4 = ip_address("8.8.8.8")
V6 = ip_address("2606:4700:4700::1111")


class Resolver:
    def __init__(self):
        self.calls = []

    async def resolve(self, hostname):
        self.calls.append(hostname)
        return DNSAnswer((str(V4),), (str(V6),))


class Handle:
    def __init__(self, peer, *, cleanup_error=False):
        self.peer = peer
        self.closes = 0
        self.cleanup_error = cleanup_error

    def peer_address(self):
        if isinstance(self.peer, Exception):
            raise self.peer
        return self.peer

    def close(self):
        self.closes += 1
        if self.cleanup_error:
            raise OSError("synthetic cleanup detail")


class Dialer:
    def __init__(self, handle):
        self.handle = handle
        self.calls = []

    async def connect(self, address, port, *, deadline):
        self.calls.append((address, port, deadline))
        return self.handle


@pytest.fixture
def run(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected DNS or network operation")

    with asyncio.Runner() as runner:
        loop = runner.get_loop()
        with monkeypatch.context() as guard:
            for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "create_connection"):
                guard.setattr(socket, name, forbidden)
            for name in ("connect", "connect_ex", "sendto"):
                guard.setattr(socket.socket, name, forbidden)
            for name in ("getaddrinfo", "create_connection", "sock_connect", "start_tls"):
                guard.setattr(loop, name, forbidden)
            yield runner.run
            assert not asyncio.all_tasks(loop)


async def destination(resolver=None, scheme="https"):
    return await validate_destination(
        f"{scheme}://Monitor.Example.INVALID:8443/status",
        approved=frozenset({(scheme, HOST, 8443)}), resolver=resolver or Resolver(),
    )


@pytest.mark.parametrize("pin", [V4, V6])
def test_pin_one_address_preserve_dns_identity_and_transfer_ownership(run, pin):
    async def scenario():
        resolver = Resolver()
        snapshot = await destination(resolver)
        handle = Handle((pin.exploded.upper(), 8443))
        dialer = Dialer(handle)
        deadline = asyncio.get_running_loop().time() + 1.0
        result = await open_pinned(snapshot, pin, connector=dialer, deadline=deadline)
        try:
            assert result.connection is handle and handle.closes == 0
            assert result.target is snapshot.target and result.address == pin
            assert dialer.calls == [(pin, 8443, deadline)]
            assert resolver.calls == [HOST]
            identity = result.tls
            assert identity.reference == identity.sni == HOST
            assert identity.verify_certificate is True
            with pytest.raises(FrozenInstanceError):
                identity.verify_certificate = False
            with pytest.raises(TypeError, match="init=False"):
                replace(identity, verify_certificate=False)
        finally:
            result.connection.close()
        assert handle.closes == 1

    run(scenario())


@pytest.mark.parametrize("pin", [V4, V6])
def test_https_literal_requires_ip_identity_without_sni(run, pin):
    async def scenario():
        host = f"[{pin}]" if pin == V6 else str(pin)
        snapshot = await validate_destination(
            "https://" + host, approved=frozenset({("https", str(pin), 443)}),
        )
        dialer = Dialer(Handle((str(pin), 443)))
        deadline = asyncio.get_running_loop().time() + 1.0
        with pytest.raises(ValueError):
            await open_pinned(replace(snapshot, addresses=(V4, V6)), pin, connector=dialer, deadline=deadline)
        result = await open_pinned(snapshot, pin, connector=dialer, deadline=deadline)
        try:
            assert dialer.calls == [(pin, 443, deadline)]
            assert result.tls.reference == pin and result.tls.sni is None
            assert result.tls.verify_certificate is True
        finally:
            result.connection.close()

    run(scenario())


def test_inconsistent_inputs_fail_before_connect(run):
    async def scenario():
        dest = await destination()
        dialer = Dialer(None)
        deadline = asyncio.get_running_loop().time() + 1.0
        for bad, pin in (
            (None, V4), (dest, str(V4)), (dest, ip_address("1.1.1.1")),
            (replace(dest, addresses=(V4, V4)), V4),
            (replace(dest, addresses=()), V4), (replace(dest, addresses=[V4]), V4),
            (replace(dest, addresses=(V4, ip_address("127.0.0.1"))), V4),
            (replace(dest, addresses=(V4, ip_address("::ffff:8.8.8.8"))), V4),
            (replace(dest, target=replace(dest.target, host=str(V4))), V4),
            (replace(dest, target=replace(dest.target, host=HOST.upper())), V4),
            (replace(dest, target=replace(dest.target, port=True)), V4),
            (replace(dest, target=replace(dest.target, port=65536)), V4),
            (replace(dest, target=replace(dest.target, scheme="ftp")), V4),
        ):
            with pytest.raises(ValueError):
                await open_pinned(bad, pin, connector=dialer, deadline=deadline)
        for invalid in (None, True, float("nan"), float("inf")):
            with pytest.raises(ValueError):
                await open_pinned(dest, V4, connector=dialer, deadline=invalid)
        assert not dialer.calls

    run(scenario())


@pytest.mark.parametrize("peer", [
    None, (), ("bad", 8443), (str(V4),), (str(V4), 8443, 0, 0), (V4, 8443),
    (str(V4), 443), (str(V4), 8443.0), (str(V6), 8443), ("::ffff:8.8.8.8", 8443),
    ("127.0.0.1", 8443), OSError("synthetic peer detail"),
])
def test_reject_unconfirmed_peer_even_if_another_address_is_approved(run, peer):
    async def scenario():
        dialer = Dialer(Handle(peer))
        with pytest.raises(PeerVerificationError) as caught:
            await open_pinned(await destination(), V4, connector=dialer,
                              deadline=asyncio.get_running_loop().time() + 1.0)
        assert caught.value.__context__ is None
        assert dialer.handle.closes == 1 and len(dialer.calls) == 1

    run(scenario())


def test_peer_failure_survives_cleanup_error(run):
    async def scenario():
        handle = Handle((f"{V6}%1", 8443), cleanup_error=True)
        with pytest.raises(PeerVerificationError) as caught:
            await open_pinned(await destination(), V6, connector=Dialer(handle),
                              deadline=asyncio.get_running_loop().time() + 1.0)
        assert handle.closes == 1
        assert caught.value.__notes__ == ["Connection cleanup failed."]

    run(scenario())


def test_connector_owns_pre_return_failure_and_no_fallback(run):
    handle = Handle(None)
    failure = TransportFailure("connection_error")

    class Failing:
        async def connect(self, address, port, *, deadline):
            try:
                assert address == V6
                raise failure
            finally:
                handle.close()

    async def scenario():
        with pytest.raises(TransportFailure) as caught:
            await open_pinned(await destination(), V6, connector=Failing(),
                              deadline=asyncio.get_running_loop().time() + 1.0)
        assert caught.value is failure and handle.closes == 1

    run(scenario())


def test_external_cancel_before_connector_returns(run):
    async def scenario():
        entered = asyncio.Event()
        handle = Handle(None)

        class Waiting:
            async def connect(self, address, port, *, deadline):
                try:
                    entered.set()
                    await asyncio.Event().wait()
                finally:
                    handle.close()

        async with asyncio.timeout(2):
            task = asyncio.create_task(open_pinned(
                await destination(), V4, connector=Waiting(), deadline=asyncio.get_running_loop().time() + 1.0,
            ))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert task.cancelled() and handle.closes == 1

    run(scenario())


def test_external_cancel_at_handoff_survives_cleanup_error(run):
    handle = Handle((str(V4), 8443), cleanup_error=True)

    class Cancelling:
        async def connect(self, address, port, *, deadline):
            asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
            return handle

    async def scenario():
        task = asyncio.create_task(open_pinned(
            await destination(), V4, connector=Cancelling(), deadline=asyncio.get_running_loop().time() + 1.0,
        ))
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        assert caught.value.__notes__ == ["Connection cleanup failed."]
        assert task.cancelled() and handle.closes == 1

    run(scenario())


def test_expired_deadline_never_dials(run):
    async def scenario():
        dialer = Dialer(None)
        with pytest.raises(TransportFailure) as caught:
            await open_pinned(await destination(), V4, connector=dialer,
                              deadline=asyncio.get_running_loop().time())
        assert caught.value.reason == "timeout" and not dialer.calls

    run(scenario())


@pytest.mark.parametrize("late_return", [False, True])
def test_stalled_or_late_connector_cannot_transfer_ownership(run, late_return):
    handle = Handle((str(V4), 8443))

    class Stalled:
        async def connect(self, address, port, *, deadline):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if late_return:
                    return handle
                handle.close()
                raise

    async def scenario():
        async with asyncio.timeout(2):
            with pytest.raises(TransportFailure) as caught:
                await open_pinned(await destination(), V4, connector=Stalled(),
                                  deadline=asyncio.get_running_loop().time() + 0.05)
            assert caught.value.reason == "timeout" and handle.closes == 1

    run(scenario())


def test_http_shares_engine_deadline_without_tls_or_budget_reset(run):
    class Transport:
        @asynccontextmanager
        async def get(self, url, **kwargs):
            deadline = current_check_deadline()
            dest = await destination(scheme="http")
            dialer = Dialer(Handle((str(V4), 8443)))
            result = await open_pinned(dest, V4, connector=dialer, deadline=deadline + 5)
            try:
                assert dialer.calls == [(V4, 8443, deadline)]
                assert result.tls is None and result.target.host == HOST
                yield ResponseHead(204, 30)
            finally:
                result.connection.close()

    async def scenario():
        assert current_check_deadline() is None
        request = CheckRequest(f"http://{HOST}:8443/status")
        assert request.timeout_seconds == 5
        assert (await check_http(request, Transport())).result == "success"
        assert current_check_deadline() is None

    run(scenario())


def test_engine_timeout_during_connect_restores_deadline(run):
    handle = Handle(None)

    class Waiting:
        async def connect(self, address, port, *, deadline):
            assert deadline == current_check_deadline()
            try:
                await asyncio.Event().wait()
            finally:
                handle.close()

    class Transport:
        @asynccontextmanager
        async def get(self, url, **kwargs):
            await open_pinned(await destination(), V6, connector=Waiting())
            pytest.fail("Stalled connection returned")
            yield

    async def scenario():
        async with asyncio.timeout(2):
            request = CheckRequest(f"https://{HOST}:8443/status", timeout_seconds=0.05)
            outcome = await check_http(request, Transport())
            assert outcome.failure_reason == "timeout" and handle.closes == 1
            assert current_check_deadline() is None

    run(scenario())


def test_swallowed_external_cancellation_cannot_transfer_handle(run):
    handle = Handle((str(V4), 8443))
    entered = asyncio.Event()

    class Late:
        async def connect(self, address, port, *, deadline):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return handle

    async def scenario():
        async with asyncio.timeout(2):
            task = asyncio.create_task(open_pinned(
                await destination(), V4, connector=Late(), deadline=asyncio.get_running_loop().time() + 1.0,
            ))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert task.cancelled() and handle.closes == 1

    run(scenario())


def test_unusable_handle_cannot_be_transferred(run):
    class MissingClose:
        def peer_address(self):
            return str(V4), 8443

    async def scenario():
        with pytest.raises(PeerVerificationError) as caught:
            await open_pinned(await destination(), V4, connector=Dialer(MissingClose()),
                              deadline=asyncio.get_running_loop().time() + 1.0)
        assert caught.value.__notes__ == ["Connection cleanup failed."]

    run(scenario())
