"""Numeric TCP and verified TLS only. No DNS or HTTP execution."""

import asyncio
import socket
import ssl
from contextvars import ContextVar
from ipaddress import IPv4Address, IPv6Address

from ..security.destination import Destination
from ..security.ip_policy import require_public
from ..security.url_policy import IPAddress
from .connection import (
    PeerVerificationError, PinnedConnection, TLSIdentity, close_on_error,
    connection_deadline, open_pinned, verify_peer,
)
from .contracts import TransportFailure


def _check_time(deadline: float) -> None:
    if asyncio.get_running_loop().time() >= deadline:
        raise TransportFailure("timeout")


class _SocketConnection:
    """One socket owner for both phases. TLS memory BIOs never own the descriptor."""

    def __init__(self, family: socket.AddressFamily) -> None:
        self.sock = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        self.session: ssl.SSLObject | None = None
        self.incoming: ssl.MemoryBIO | None = None
        self.outgoing: ssl.MemoryBIO | None = None

    def peer_address(self) -> tuple[str, int]:
        peer = self.sock.getpeername()
        if type(peer) is tuple:
            if self.sock.family == socket.AF_INET and len(peer) == 2:
                return peer
            if (self.sock.family == socket.AF_INET6 and len(peer) == 4
                    and type(peer[2]) is int and 0 <= peer[2] <= 0xFFFFF
                    and type(peer[3]) is int and peer[3] == 0):
                return peer[0], peer[1]
        raise PeerVerificationError("Invalid socket peer.")

    def close(self) -> None:
        # Immediate release, without waiting for a TLS close_notify exchange.
        self.session = self.incoming = self.outgoing = None
        self.sock.close()

    async def handshake(self, identity: TLSIdentity, deadline: float) -> None:
        loop = asyncio.get_running_loop()
        # Loading system trust can involve disk I/O. The worker never sees the socket.
        admission = tls_admission.get()
        context = await asyncio.to_thread(_client_context) if admission is None else await admission.load(deadline)
        _check_time(deadline)
        if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
            raise TransportFailure("tls_error")
        self.incoming = ssl.MemoryBIO()
        self.outgoing = ssl.MemoryBIO()
        # OpenSSL checks IP SANs and omits SNI for numeric reference identities.
        session = context.wrap_bio(
            self.incoming, self.outgoing, server_hostname=str(identity.reference),
        )
        while True:
            _check_time(deadline)
            try:
                session.do_handshake()
            except ssl.SSLWantReadError:
                complete = False
            else:
                complete = True
            if self.outgoing.pending:
                _check_time(deadline)
                await loop.sock_sendall(self.sock, self.outgoing.read())
            if complete:
                self.session = session
                return
            _check_time(deadline)
            data = await loop.sock_recv(self.sock, 16384)
            if not data:
                raise TransportFailure("tls_error")
            self.incoming.write(data)
            # Even a continuously readable socket must yield to cancellation.
            await asyncio.sleep(0)


def _client_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.hostname_checks_common_name = False
    context.keylog_filename = None
    return context


class TLSAdmission:
    """Per-dispatcher cap on unfinished trust loads in the owner loop's executor."""

    def __init__(self, capacity: int) -> None:
        self._slots = asyncio.BoundedSemaphore(capacity)
        self._retired = False
        self._pending: set[asyncio.Future] = set()

    async def drain(self) -> None:
        """Called only after dispatcher admission and all consumers have stopped."""
        if self._pending:
            await asyncio.wait(tuple(self._pending))
        if self._retired:
            raise RuntimeError("TLS submission state unknown.")

    async def load(self, deadline: float) -> ssl.SSLContext:
        await self._slots.acquire()
        try:
            _check_time(deadline)
            if self._retired:
                raise RuntimeError("TLS admission retired.")
            try:
                job = asyncio.get_running_loop().run_in_executor(None, _client_context)
            except Exception:
                # Submission may already have queued work. Never replace the pool here.
                self._retired = True
                raise RuntimeError("TLS submission failed.") from None
        except BaseException:
            self._slots.release()
            raise

        self._pending.add(job)

        def finished(done: asyncio.Future) -> None:
            self._pending.remove(done)
            self._slots.release()
            if not done.cancelled():
                done.exception()

        job.add_done_callback(finished)
        # Cancellation detaches the waiter. Only terminal work returns its permit.
        return await asyncio.shield(job)


tls_admission = ContextVar[TLSAdmission | None]("tls_admission", default=None)


class _TCPConnector:
    async def connect(self, address: IPAddress, port: int, *, deadline: float) -> _SocketConnection:
        if type(address) not in (IPv4Address, IPv6Address) or type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Expected a numeric endpoint.")
        require_public(address)
        family = socket.AF_INET if isinstance(address, IPv4Address) else socket.AF_INET6
        numeric = str(address)
        _check_time(deadline)
        handle = None
        try:
            try:
                # Require the same numeric fast path as SelectorEventLoop.sock_connect.
                socket.inet_pton(family, numeric)
                handle = _SocketConnection(family)
                handle.sock.setblocking(False)
                _check_time(deadline)
                await asyncio.get_running_loop().sock_connect(handle.sock, (numeric, port))
            except TimeoutError:
                failure = TransportFailure("timeout")
            except OSError:
                failure = TransportFailure("connection_error")
            else:
                verify_peer(handle, address, port)
                return handle
            # Outside the handler to avoid retaining raw network exception context.
            raise failure
        except BaseException as error:
            if handle is not None:
                close_on_error(handle, error)
            raise


async def open_connection(
    destination: Destination, address: IPAddress, *, deadline: float | None = None,
) -> PinnedConnection:
    """Open one freshly approved endpoint. Caller closes result.connection in finally."""
    deadline = connection_deadline(deadline)
    pinned = await open_pinned(destination, address, connector=_TCPConnector(), deadline=deadline)
    handle = pinned.connection
    try:
        identity = pinned.tls
        if identity is None:
            return pinned
        if not isinstance(handle, _SocketConnection):
            raise TypeError("Expected a socket connection.")
        _check_time(deadline)
        task = asyncio.current_task()
        cancellations = task.cancelling()
        timeout = asyncio.timeout_at(deadline)
        try:
            async with timeout:
                await asyncio.sleep(0)
                _check_time(deadline)
                await handle.handshake(identity, deadline)
                await asyncio.sleep(0)
        except TimeoutError:
            failure = TransportFailure("timeout")
        except (OSError, ValueError):
            failure = TransportFailure("tls_error")
        else:
            if task.cancelling() > cancellations:
                raise asyncio.CancelledError
            if timeout.expired():
                raise TransportFailure("timeout")
            _check_time(deadline)
            verify_peer(handle, address, destination.target.port)
            if task.cancelling() > cancellations:
                raise asyncio.CancelledError
            _check_time(deadline)
            return pinned
        raise failure
    except BaseException as error:
        close_on_error(handle, error)
        raise
