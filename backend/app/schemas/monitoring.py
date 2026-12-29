from datetime import UTC, datetime
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator, AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, model_validator,
)


def _decimal(value: object) -> object:
    if isinstance(value, str) and not (value.isascii() and value.isdecimal()):
        raise ValueError("Expected decimal digits.")
    return value


def _boolean(value: object) -> object:
    if isinstance(value, str) and value.lower() not in ("true", "false"):
        raise ValueError("Expected true or false.")
    return value


def _timestamp(value: object) -> object:
    # AwareDatetime alone also accepts numeric Unix timestamps.
    if not isinstance(value, str) or "T" not in value.upper():
        raise ValueError("Expected an ISO 8601 timestamp with a timezone.")
    return value


def _utc(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC)
    except OverflowError:
        raise ValueError("Instant outside the supported UTC range.") from None


MonitorID = Annotated[int, Field(ge=1, le=2**63 - 1), BeforeValidator(_decimal)]
UTCInstant = Annotated[AwareDatetime, AfterValidator(_utc)]
TimeFilter = Annotated[UTCInstant, BeforeValidator(_timestamp)]
Failure = Literal["http_status", "dns_error", "connection_error", "tls_error", "timeout", "header_limit"]


class Mutation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _name(value: str) -> str:
    if not value.strip() or not value.isprintable():
        raise ValueError("Invalid name.")
    return value


class Configuration(Mutation):
    name: Annotated[str, Field(min_length=1, max_length=200), AfterValidator(_name)]
    interval_seconds: Annotated[int, Field(ge=30, le=2**31 - 1)]


class Target(Mutation):
    url: Annotated[str, Field(min_length=1, max_length=2048)]


class CreateMonitor(Configuration, Target):
    interval_seconds: Annotated[int, Field(ge=30, le=2**31 - 1)] = 60


class Lifecycle(Mutation):
    lifecycle: Literal["active", "paused", "archived"]


class Approval(Mutation):
    url_version: Annotated[int, Field(ge=1, le=2**31 - 1)]
    approved: bool


class ApprovalState(Approval):
    effective: bool


class Pagination(BaseModel):
    limit: Annotated[int, Field(ge=1, le=100), BeforeValidator(_decimal)] = 50
    offset: Annotated[int, Field(ge=0, le=2**63 - 1), BeforeValidator(_decimal)] = 0


class MonitorQuery(Pagination):
    include_archived: Annotated[bool, BeforeValidator(_boolean)] = False


class HistoryQuery(Pagination):
    url_version: Annotated[int, Field(ge=1, le=2**31 - 1), BeforeValidator(_decimal)] | None = None
    start: TimeFilter | None = Field(None, description="Inclusive ISO 8601 timestamp with timezone.")
    end: TimeFilter | None = Field(None, description="Exclusive ISO 8601 timestamp with timezone.")

    @model_validator(mode="after")
    def valid_period(self) -> Self:
        if self.start is not None and self.end is not None and self.start >= self.end:
            raise ValueError("Start must precede end.")
        return self


class Page[T](BaseModel):
    items: list[T]
    limit: int
    offset: int


class _Response(BaseModel):
    model_config = ConfigDict(from_attributes=True, strict=True)


class MonitorResponse(_Response):
    id: int
    name: str
    url: str
    interval_seconds: int
    lifecycle: Literal["active", "paused", "archived"]
    status: Literal["unknown", "up", "down"]
    url_version: int
    config_generation: int
    consecutive_successes: int
    consecutive_failures: int
    last_valid_check_at: UTCInstant | None
    next_check_at: UTCInstant | None
    created_at: UTCInstant
    updated_at: UTCInstant


class MonitorURLVersionResponse(_Response):
    monitor_id: int
    version: int
    url: str
    created_at: UTCInstant


class CheckResultResponse(_Response):
    id: int
    monitor_id: int
    url_version: int
    url_snapshot: str
    config_generation: int
    scheduled_at: UTCInstant
    started_at: UTCInstant | None
    completed_at: UTCInstant
    result: Literal["success", "failure", "blocked", "missed"]
    http_status: int | None
    response_time_ms: int | None
    elapsed_ms: int | None
    failure_reason: Failure | None
    exclusion_reason: Literal["monitor_paused", "monitor_archived", "url_changed", "config_changed"] | None


class IncidentResponse(_Response):
    id: int
    monitor_id: int
    url_version: int
    url_snapshot: str
    opened_at: UTCInstant
    closed_at: UTCInstant | None
    cause: Failure
    closure_reason: Literal["recovered", "monitor_archived", "url_changed"] | None
