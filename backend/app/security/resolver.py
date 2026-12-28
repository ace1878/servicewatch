"""Loop-owned system resolver. Address approval stays in validate_destination."""

import asyncio
import math
import socket
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass

from .destination import DNSAnswer, Resolver, ResolverFailure
from .url_policy import TargetURL, parse_target


def _lookup(host: str, port: int) -> DNSAnswer:
    try:
        rows = socket.getaddrinfo(
            host, port, socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP,
        )
    except OSError:
        raise ResolverFailure from None
    if type(rows) is not list or not rows:
        raise ResolverFailure
    a, aaaa = [], []
    for row in rows:
        if type(row) is not tuple or len(row) != 5:
            raise ResolverFailure
        family, kind, protocol, canonical, endpoint = row
        if (type(family) not in (int, socket.AddressFamily)
                or family not in (socket.AF_INET, socket.AF_INET6)
                or type(kind) not in (int, socket.SocketKind) or kind != socket.SOCK_STREAM
                or type(protocol) is not int or protocol != socket.IPPROTO_TCP
                or type(canonical) is not str or canonical != ""
                or type(endpoint) is not tuple):
            raise ResolverFailure
        ipv4 = family == socket.AF_INET
        if (len(endpoint) != (2 if ipv4 else 4)
                or type(endpoint[0]) is not str or not 1 <= len(endpoint[0]) <= 45
                or any(type(n) is not int for n in endpoint[1:])
                or endpoint[1] != port or (not ipv4 and endpoint[2:] != (0, 0))):
            raise ResolverFailure
        try:
            socket.inet_pton(family, endpoint[0])
        except (OSError, ValueError):
            raise ResolverFailure from None
        # Keep every record, including duplicates. The destination layer parses
        # each string with its declared IP family before policy and deduplication.
        (a if ipv4 else aaaa).append(endpoint[0])
    return DNSAnswer(tuple(a), tuple(aaaa))


class SystemResolver:
    """Share one instance on its creating event loop. Close before loop shutdown."""

    def __init__(self, capacity: int = 4) -> None:
        if type(capacity) is not int or capacity < 1:
            raise ValueError("Expected a positive DNS capacity.")
        self._loop = asyncio.get_running_loop()
        self._pool = ThreadPoolExecutor(max_workers=capacity, thread_name_prefix="servicewatch-dns")
        self._capacity = capacity
        self._pending: set[asyncio.Event] = set()
        self._space = asyncio.Event()
        self._closed = False

    def _check_owner(self) -> None:
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("Wrong resolver event loop.")

    def for_url(self, raw: str, *, deadline: float) -> Resolver:
        """Bind the existing hostname-only protocol to one canonical target and port."""
        self._check_owner()
        if self._closed:
            raise RuntimeError("Resolver closed.")
        if type(deadline) is not float or not math.isfinite(deadline):
            raise ValueError("Expected an absolute loop deadline.")
        return _BoundResolver(self, parse_target(raw), deadline)

    def close(self) -> None:
        """Stop admission and wake callers. Never join running OS lookups here."""
        self._check_owner()
        if not self._closed:
            self._closed = True
            self._space.set()
            for ready in self._pending:
                ready.set()
            self._pool.shutdown(wait=False, cancel_futures=True)

    async def retire(self) -> None:
        """After consumers drain, join even lookups whose callers timed out."""
        self.close()
        await asyncio.to_thread(self._pool.shutdown, wait=True, cancel_futures=True)

    def _finish(self, ready: asyncio.Event) -> None:
        self._pending.remove(ready)
        self._space.set()
        ready.set()

    async def _resolve(self, host: str, port: int, deadline: float) -> DNSAnswer:
        self._check_owner()
        while len(self._pending) >= self._capacity and not self._closed:
            self._space.clear()
            await self._space.wait()
        if self._closed:
            raise RuntimeError("Resolver closed.")
        if self._loop.time() >= deadline:
            raise TimeoutError

        # No suspension between admission and submit. The worker, not the
        # awaiting task, owns this slot until completion.
        ready = asyncio.Event()
        self._pending.add(ready)
        try:
            job = self._pool.submit(_lookup, host, port)
        except BaseException:
            self._finish(ready)
            # A failed submit may already have queued work without giving us
            # its future. Retire the pool rather than risk unaccounted retries.
            self.close()
            raise

        def completed(done: Future[DNSAnswer]) -> None:
            if not done.cancelled():
                done.exception()  # Also account for failures after caller cancellation.
            try:
                self._loop.call_soon_threadsafe(self._finish, ready)
            except RuntimeError:
                if not self._loop.is_closed():
                    raise

        job.add_done_callback(completed)
        await ready.wait()
        if self._closed:
            raise RuntimeError("Resolver closed.")
        if self._loop.time() >= deadline:
            raise TimeoutError
        return job.result()  # Only the completion callback signalled readiness.


@dataclass(frozen=True, slots=True, repr=False)
class _BoundResolver:
    owner: SystemResolver
    target: TargetURL
    deadline: float

    async def resolve(self, hostname: str) -> DNSAnswer:
        if type(hostname) is not str or hostname != self.target.host:
            raise ValueError("Expected the bound DNS hostname.")
        try:
            async with asyncio.timeout_at(self.deadline):
                return await self.owner._resolve(hostname, self.target.port, self.deadline)
        except (TimeoutError, ResolverFailure):
            error = ResolverFailure()
        except Exception:
            error = RuntimeError("Unexpected resolver error.")
        raise error
