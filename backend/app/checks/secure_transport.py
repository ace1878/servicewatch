"""One fresh approval and one pinned HTTP exchange. No automatic registration."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal

from ..security.destination import (
    Destination, ResolutionFailed, Resolver, UnapprovedOrigin, validate_destination,
)
from ..security.resolver import SystemResolver
from ..security.url_policy import IPAddress, Origin, TargetURL, parse_target
from .adapters import _check_time
from .connection import connection_deadline
from .contracts import MAX_HEAD, TransportFailure, validate_header_budget
from .http_transport import HTTPHead, _response_head, get_response_head


async def _approved_pin(
    url: str, approved: frozenset[Origin], bound: Resolver, deadline: float,
) -> tuple[Destination, IPAddress]:
    _check_time(deadline)
    try:
        destination = await validate_destination(url, approved=approved, resolver=bound)
    except ResolutionFailed:
        _check_time(deadline)
        failure = TransportFailure("dns_error")
    else:
        await asyncio.sleep(0)  # Deliver pending cancellation before HTTP handoff.
        _check_time(deadline)
        return destination, destination.addresses[0]
    raise failure


async def get_secure_head(
    url: str, *, approved: frozenset[Origin], resolver: SystemResolver,
    deadline: float | None = None, max_header_bytes: int = MAX_HEAD,
) -> HTTPHead:
    """Borrow the owner loop's resolver and the earliest absolute check deadline."""
    deadline = connection_deadline(deadline)
    _check_time(deadline)
    if type(resolver) is not SystemResolver:
        raise TypeError("Expected the shared system resolver.")
    validate_header_budget(max_header_bytes)

    timeout = asyncio.timeout_at(deadline)
    try:
        async with timeout:
            bound = resolver.for_url(url, deadline=deadline)
            destination, address = await _approved_pin(url, approved, bound, deadline)
            head = await get_response_head(
                destination, address, deadline=deadline, max_header_bytes=max_header_bytes,
            )
    except TimeoutError:
        if not timeout.expired():
            raise
        failure = TransportFailure("timeout")
    else:
        _check_time(deadline)
        return head
    raise failure


@dataclass(frozen=True, slots=True, repr=False)
class SecureTransport:
    """Bind one trusted monitor/version identity to check_http, borrowing a shared resolver.

    approved_url must fetch the currently authorized URL for this exact pair,
    or return None for missing, revoked or superseded approval. Never cache it here.
    """

    monitor_id: int
    url_version: int
    approved_url: Callable[[int, int], Awaitable[str | None]]
    resolver: SystemResolver

    def __post_init__(self) -> None:
        if any(type(n) is not int or n <= 0 for n in (self.monitor_id, self.url_version)):
            raise ValueError("Expected a positive monitor ID and URL version.")
        if type(self.resolver) is not SystemResolver or not callable(self.approved_url):
            raise TypeError("Expected an approval provider and shared system resolver.")

    async def _current_url(self) -> str | None:
        try:
            return await self.approved_url(self.monitor_id, self.url_version)
        except Exception:
            # Provider failures are internal errors, never endpoint failures.
            pass
        raise RuntimeError("Origin approval lookup failed.")

    def _approval_target(self, current: str) -> TargetURL:
        return parse_target(current)

    def _on_authorized(self) -> None:
        """Synchronous checkpoint for scheduled checks only."""

    @asynccontextmanager
    async def get(
        self, url: str, *, max_header_bytes: int, follow_redirects: Literal[False],
    ) -> AsyncIterator[HTTPHead]:
        if follow_redirects is not False:
            raise ValueError("Redirects are not supported.")
        validate_header_budget(max_header_bytes)
        deadline = connection_deadline(None)  # check_http owns the entire timeout scope.
        _check_time(deadline)
        bound = self.resolver.for_url(url, deadline=deadline)  # Syntax and owner check only.
        current = await self._current_url()
        await asyncio.sleep(0)  # Check for cancellation before submitting DNS work.
        _check_time(deadline)
        if current is None:
            raise UnapprovedOrigin
        target = self._approval_target(current)
        if target != parse_target(url):
            raise UnapprovedOrigin
        _check_time(deadline)
        self._on_authorized()
        destination, address = await _approved_pin(url, frozenset({target.origin}), bound, deadline)
        async with _response_head(
            destination, address, deadline=deadline, max_header_bytes=max_header_bytes,
        ) as head:
            yield head
        await asyncio.sleep(0)  # Deliver cancellation requested during synchronous close.
