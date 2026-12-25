from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal, Protocol, get_args


TransportReason = Literal["dns_error", "connection_error", "tls_error", "timeout", "header_limit"]
MAX_HEAD = 32 * 1024
_MAX_MS = 2**31 - 1  # PostgreSQL INTEGER


def validate_header_budget(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= MAX_HEAD:
        raise ValueError(f"Expected a response head limit from 1 to {MAX_HEAD}.")


@dataclass(frozen=True, slots=True)
class CheckRequest:
    """Checking syntax here does not authorize the destination."""

    url: str = field(repr=False)
    timeout_seconds: float = 5.0
    max_header_bytes: int = MAX_HEAD

    def __post_init__(self) -> None:
        if not isinstance(self.url, str) or not self.url.strip() or "\x00" in self.url:
            raise ValueError("Expected a nonblank approved URL without NUL characters.")
        if type(self.timeout_seconds) not in (int, float) or not 0 < self.timeout_seconds <= _MAX_MS / 1000:
            raise ValueError("Expected a positive timeout representable in milliseconds.")
        validate_header_budget(self.max_header_bytes)


def _validate_status(status: int) -> None:
    if type(status) is not int or not 100 <= status <= 599:
        raise ValueError("Expected an HTTP status from 100 to 599.")


def _validate_failure(reason: TransportReason, status: int | None) -> None:
    if type(reason) is not str or reason not in get_args(TransportReason):
        raise ValueError("Unknown transport failure.")
    if status is not None:
        if reason not in ("header_limit", "timeout"):
            raise ValueError("Unexpected HTTP status before response.")
        _validate_status(status)


@dataclass(frozen=True, slots=True)
class ResponseHead:
    """Complete head only. Count raw status line, all field lines and final CRLF."""

    status: int
    header_bytes: int

    def __post_init__(self) -> None:
        _validate_status(self.status)
        if type(self.header_bytes) is not int or self.header_bytes <= 0:
            raise ValueError("Expected a positive response head size.")


class TransportFailure(Exception):
    """An expected failure before complete headers. Never include raw diagnostics."""

    def __init__(self, reason: TransportReason, status: int | None = None) -> None:
        _validate_failure(reason, status)
        super().__init__(reason)
        self.reason = reason
        self.status = status


class Transport(Protocol):
    def get(
        self, url: str, *, max_header_bytes: int, follow_redirects: Literal[False],
    ) -> AbstractAsyncContextManager[ResponseHead]:
        """One GET. Enforce the byte cap during parsing and yield immediately at
        complete headers, or raise TransportFailure. Never follow redirects or
        read the body. Release resources even on failed entry or cancellation,
        propagate cancellation and never suppress exceptions.
        """
        ...


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    result: Literal["success", "failure"] = field(init=False)
    failure_reason: Literal["http_status"] | TransportReason | None
    http_status: int | None
    response_time_ms: int | None
    elapsed_ms: int
    started_at: datetime
    completed_at: datetime

    def __post_init__(self) -> None:
        if any(t.tzinfo is not UTC for t in (self.started_at, self.completed_at)):
            raise ValueError("Expected UTC timestamps.")
        if self.completed_at < self.started_at:
            raise ValueError("Completion precedes start.")
        if type(self.elapsed_ms) is not int or not 0 <= self.elapsed_ms <= _MAX_MS:
            raise ValueError("Invalid elapsed time.")
        if self.failure_reason is None or self.failure_reason == "http_status":
            if self.http_status is None:
                raise ValueError("Missing HTTP status.")
            _validate_status(self.http_status)
            if (200 <= self.http_status < 300) != (self.failure_reason is None):
                raise ValueError("HTTP status and failure reason disagree.")
            if type(self.response_time_ms) is not int or not 0 <= self.response_time_ms <= self.elapsed_ms:
                raise ValueError("Invalid response time.")
        else:
            _validate_failure(self.failure_reason, self.http_status)
            if self.response_time_ms is not None:
                raise ValueError("Incomplete headers cannot have a response time.")
        object.__setattr__(self, "result", "success" if self.failure_reason is None else "failure")
