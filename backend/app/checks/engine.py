import asyncio
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from time import monotonic_ns

from .contracts import CheckOutcome, CheckRequest, ResponseHead, Transport, TransportFailure


_deadline = ContextVar[float | None]("check_deadline", default=None)


def current_check_deadline() -> float | None:
    """The absolute loop deadline shared by all transport phases of this check."""
    return _deadline.get()


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def check_http(
    request: CheckRequest,
    transport: Transport,
    *,
    clock_ns: Callable[[], int] = monotonic_ns,
    utc_now: Callable[[], datetime] = _utc_now,
) -> CheckOutcome:
    """Run one check in the calling task. Only explicit transport failures are classified."""
    started = utc_now()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + request.timeout_seconds
    start_ns = clock_ns()
    timeout = asyncio.timeout_at(deadline)
    status = response_ms = None
    token = _deadline.set(deadline)
    try:
        async with timeout:
            async with transport.get(
                request.url, max_header_bytes=request.max_header_bytes, follow_redirects=False,
            ) as head:
                received_ns = clock_ns()
                if not isinstance(head, ResponseHead):
                    raise TypeError("Transport must yield a complete ResponseHead.")
                status = head.status
                if head.header_bytes > request.max_header_bytes:
                    raise TransportFailure("header_limit", status)
                response_ms = (received_ns - start_ns) // 1_000_000
                reason = None if 200 <= status < 300 else "http_status"
    except TransportFailure as error:
        reason, status, response_ms = error.reason, error.status, None
    except TimeoutError:
        if not timeout.expired():
            raise
        reason = "timeout"
    finally:
        _deadline.reset(token)

    elapsed_ns = clock_ns() - start_ns
    # A late return can race the loop's deadline callback or suppress its cancellation.
    if timeout.expired() or loop.time() >= deadline or elapsed_ns >= request.timeout_seconds * 1_000_000_000:
        reason, response_ms = "timeout", None

    completed = utc_now()
    return CheckOutcome(
        failure_reason=reason, http_status=status, response_time_ms=response_ms,
        elapsed_ms=elapsed_ns // 1_000_000, started_at=started, completed_at=max(started, completed),
    )
