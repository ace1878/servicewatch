"""Sequential application bytes over one verified connection. No HTTP framing."""

import asyncio
import ssl
from collections.abc import Awaitable, Callable
from typing import Protocol

from ..security.destination import Destination
from ..security.url_policy import IPAddress
from .adapters import _SocketConnection, _check_time, open_connection
from .connection import close_on_error, connection_deadline
from .contracts import TransportFailure


MAX_READ = 16 * 1024
_CHUNK = 16 * 1024
_MAX_OUTPUT = 64 * 1024  # Fail closed on an excessive burst from a single SSL call.


class ApplicationStream(Protocol):
    async def read(self, limit: int) -> bytes:
        """Return up to limit bytes, or b'' at clean EOF."""
        ...

    async def write_all(self, data: bytes) -> None:
        """Send all bytes locally. A failed write may already have sent a prefix."""
        ...

    def close(self) -> None:
        """Release an idle stream immediately. Cancel and await active I/O first."""
        ...


async def open_stream(
    destination: Destination, address: IPAddress, *, deadline: float | None = None,
) -> ApplicationStream:
    """Open once with the existing pin and deadline. Caller closes in finally."""
    deadline = connection_deadline(deadline)
    pinned = await open_connection(destination, address, deadline=deadline)
    handle = pinned.connection
    try:
        if not isinstance(handle, _SocketConnection):
            raise TypeError("Expected a socket connection.")
        return _Stream(handle, pinned.tls is not None, deadline)
    except BaseException as error:
        close_on_error(handle, error)
        raise


class _Stream:
    def __init__(self, handle: _SocketConnection, tls: bool, deadline: float) -> None:
        self._loop = asyncio.get_running_loop()
        self._handle = handle
        self._tls = tls  # Never infer permission to send plaintext from absent TLS state.
        self._deadline = deadline
        self._busy = self._closed = self._eof = False

    def close(self) -> None:
        if self._busy:
            raise RuntimeError("I/O in progress.")
        if self._closed:
            return
        self._closed = True
        try:
            self._handle.close()
            return
        except OSError:
            pass
        raise TransportFailure("connection_error")

    async def _run[T](self, operation: Callable[[float], Awaitable[T]]) -> T:
        if self._closed or self._busy or asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("Stream closed, busy or on another event loop.")
        deadline = connection_deadline(self._deadline)
        self._busy = True
        try:
            try:
                _check_time(deadline)
                async with asyncio.timeout_at(deadline):
                    result = await operation(deadline)
                    # Buffered operations can otherwise starve cancellation.
                    await asyncio.sleep(0)
                _check_time(deadline)
                return result
            except TimeoutError:
                failure = TransportFailure("timeout")
            except ssl.SSLError:
                failure = TransportFailure("tls_error")
            except OSError:
                failure = TransportFailure("connection_error")
            raise failure
        except BaseException as error:
            self._closed = True
            close_on_error(self._handle, error)
            raise
        finally:
            self._busy = False

    async def read(self, limit: int) -> bytes:
        if type(limit) is not int or not 1 <= limit <= MAX_READ:
            raise ValueError("Expected a read limit from 1 to 16384.")

        async def receive(deadline: float) -> bytes:
            if self._eof:
                return b""
            if self._tls:
                data = await self._pump(lambda session: session.read(limit), deadline)
            else:
                data = await self._loop.sock_recv(self._handle.sock, limit)
            self._eof = not data
            return data

        return await self._run(receive)

    async def write_all(self, data: bytes) -> None:
        if type(data) is not bytes:
            raise TypeError("Expected bytes.")
        if self._eof:
            raise RuntimeError("Stream at EOF.")

        async def send(deadline: float) -> None:
            remaining = memoryview(data)
            while remaining:
                _check_time(deadline)
                chunk = remaining[:_CHUNK]
                if self._tls:
                    count = await self._pump(lambda session: session.write(chunk), deadline)
                    if not 0 < count <= len(chunk):
                        raise TransportFailure("tls_error")
                else:
                    await self._loop.sock_sendall(self._handle.sock, chunk)
                    count = len(chunk)
                remaining = remaining[count:]
                if remaining:
                    await asyncio.sleep(0)

        await self._run(send)

    async def _pump[T](self, operation: Callable[[ssl.SSLObject], T], deadline: float) -> T:
        handle = self._handle
        session, incoming, outgoing = handle.session, handle.incoming, handle.outgoing
        if session is None or incoming is None or outgoing is None:
            raise TransportFailure("tls_error")
        while True:
            _check_time(deadline)
            try:
                result = operation(session)
            except ssl.SSLWantReadError:
                need_input = True
            else:
                need_input = False
            # A plain EOF after WANT_READ cannot supply a missing close_notify.
            if incoming.eof or outgoing.pending > _MAX_OUTPUT:
                raise TransportFailure("tls_error")
            # Flush even on WANT_READ and after successful reads (control records).
            while outgoing.pending:
                _check_time(deadline)
                await self._loop.sock_sendall(handle.sock, outgoing.read(_CHUNK))
                if outgoing.pending:
                    await asyncio.sleep(0)
            if not need_input:
                return result

            # Retry only after new input, using the identical operation and buffer.
            _check_time(deadline)
            room = _CHUNK - incoming.pending
            if room <= 0:
                raise TransportFailure("tls_error")
            encrypted = await self._loop.sock_recv(handle.sock, room)
            if encrypted:
                incoming.write(encrypted)
            else:
                # OpenSSL must distinguish a missing close_notify from a clean EOF.
                incoming.write_eof()
            await asyncio.sleep(0)
