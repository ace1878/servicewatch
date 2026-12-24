"""One fresh approval and one pinned HTTP exchange. No engine registration."""

import asyncio

from ..security.destination import ResolutionFailed, validate_destination
from ..security.resolver import SystemResolver
from ..security.url_policy import Origin
from .adapters import _check_time
from .connection import connection_deadline
from .contracts import TransportFailure
from .http_transport import HTTPHead, MAX_HEAD, get_response_head


async def get_secure_head(
    url: str, *, approved: frozenset[Origin], resolver: SystemResolver,
    deadline: float | None = None, max_header_bytes: int = MAX_HEAD,
) -> HTTPHead:
    """Borrow the owner loop's resolver and the earliest absolute check deadline."""
    deadline = connection_deadline(deadline)
    _check_time(deadline)
    if type(resolver) is not SystemResolver:
        raise TypeError("Expected the shared system resolver.")
    if type(max_header_bytes) is not int or not 1 <= max_header_bytes <= MAX_HEAD:
        raise ValueError("Expected a response head limit from 1 to 32768.")

    timeout = asyncio.timeout_at(deadline)
    try:
        async with timeout:
            bound = resolver.for_url(url, deadline=deadline)
            destination = await validate_destination(url, approved=approved, resolver=bound)
            # The policy returns unique A then AAAA records, in family order.
            address = destination.addresses[0]
            await asyncio.sleep(0)  # Deliver pending cancellation before handing off.
            _check_time(deadline)
            head = await get_response_head(
                destination, address, deadline=deadline, max_header_bytes=max_header_bytes,
            )
    except ResolutionFailed:
        _check_time(deadline)
        failure = TransportFailure("dns_error")
    except TimeoutError:
        if not timeout.expired():
            raise
        failure = TransportFailure("timeout")
    else:
        _check_time(deadline)
        return head
    raise failure
