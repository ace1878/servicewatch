"""One due check. Keep monitor locks and session lifetimes outside the exchange."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.checks.contracts import CheckOutcome, CheckRequest
from backend.app.checks.engine import check_http
from backend.app.checks.secure_transport import SecureTransport
from backend.app.models import CheckResult, Incident, Monitor
from backend.app.repositories._validation import as_utc
from backend.app.repositories.check_results import CheckResultRepository
from backend.app.repositories.incidents import IncidentRepository
from backend.app.repositories.monitors import MonitorRepository
from backend.app.security.destination import UnapprovedOrigin
from backend.app.security.ip_policy import ForbiddenAddress
from backend.app.security.resolver import SystemResolver
from backend.app.security.url_policy import InvalidURL, TargetURL, parse_target


type Approval = Callable[[AsyncSession, int, int], Awaitable[str | None]]
type Observation = CheckOutcome | Literal["blocked", "missed"]
type Disposition = Literal[
    "success", "failure", "blocked", "missed", "invalid", "excluded",
    "duplicate", "superseded", "absent", "not_due",
]


def _provider_target(value: str) -> TargetURL:
    try:
        return parse_target(value)
    except InvalidURL:
        pass
    raise RuntimeError("Invalid approval provider response.")


@dataclass(frozen=True, slots=True, repr=False)
class _ScheduledTransport(SecureTransport):
    """One instance per exchange. A lookup alone does not authorize a check."""

    authorized: asyncio.Event = field(default_factory=asyncio.Event, init=False, compare=False)

    def _approval_target(self, current: str) -> TargetURL:
        return _provider_target(current)

    def _on_authorized(self) -> None:
        self.authorized.set()


@dataclass(frozen=True, slots=True)
class Execution:
    monitor_id: int
    url_version: int
    config_generation: int
    scheduled_at: datetime
    next_check_at: datetime
    interval_seconds: int
    request: CheckRequest = field(repr=False)

    def exclusion(self, monitor: Monitor) -> str | None:
        if monitor.lifecycle != "active":
            return "monitor_" + monitor.lifecycle
        if monitor.url_version != self.url_version or monitor.url != self.request.url:
            return "url_changed"
        if monitor.config_generation != self.config_generation or monitor.interval_seconds != self.interval_seconds:
            return "config_changed"
        return None


async def _apply(session: AsyncSession, monitor: Monitor, outcome: CheckOutcome) -> None:
    """The parent monitor is locked before reading or locking any incident."""
    incidents = IncidentRepository(session)
    opened = await incidents.get_open_for_monitor(monitor.id)
    if opened and (opened.url_version != monitor.url_version or opened.url_snapshot != monitor.url):
        raise RuntimeError("Open incident does not match current monitor.")

    monitor.last_valid_check_at = outcome.completed_at
    if outcome.result == "success":
        monitor.consecutive_failures = 0
        monitor.consecutive_successes += 1
        if opened is None:
            monitor.status = "up"
        elif monitor.consecutive_successes >= 2:
            await incidents.close(opened.id, outcome.completed_at, "recovered")
            monitor.status = "up"
    else:
        monitor.consecutive_successes = 0
        monitor.consecutive_failures += 1
        if opened is None and monitor.consecutive_failures >= 3:
            await incidents.add(Incident(
                monitor_id=monitor.id, url_version=monitor.url_version, url_snapshot=monitor.url,
                opened_at=outcome.completed_at, cause=outcome.failure_reason,
            ))
            monitor.status = "down"


class MonitoringService:
    """Internal worker for the single dispatcher. Approval is a trusted local read.

    The provider must use the supplied transaction without committing or doing
    network I/O. Grant/revoke writers must lock the same monitor first.
    """

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], approval: Approval,
        resolver: SystemResolver, clock: Callable[[], datetime],
    ) -> None:
        self.sessions = sessions
        self.approval = approval
        self.resolver = resolver
        self.clock = clock

    async def _claim(self, monitor_id: int) -> Execution | Literal["invalid"] | None:
        async with self.sessions.begin() as session:
            monitor = await MonitorRepository(session).get_for_update(monitor_id)
            if monitor is None or monitor.lifecycle != "active":
                return None
            now = as_utc(self.clock())
            due = as_utc(monitor.next_check_at or monitor.created_at)
            if due > now:
                return None
            # Consume the slot before I/O. Never replay a backlog after restart.
            monitor.next_check_at = now + timedelta(seconds=monitor.interval_seconds)
            latest = await CheckResultRepository(session).latest_schedule(monitor.id, monitor.config_generation)
            if latest is not None and latest >= due:
                return None
            try:
                request = CheckRequest(monitor.url)
            except ValueError:
                # Consume even an invalid legacy slot so it cannot starve other targets.
                return "invalid"
            return Execution(
                monitor.id, monitor.url_version, monitor.config_generation, due,
                monitor.next_check_at, monitor.interval_seconds, request,
            )

    async def _approval(self, session: AsyncSession, job: Execution) -> str | None:
        try:
            return await self.approval(session, job.monitor_id, job.url_version)
        except Exception:
            pass
        raise RuntimeError("Approval lookup failed.")

    async def _exchange(self, job: Execution) -> Observation:
        async def current(monitor_id: int, version: int) -> str | None:
            async with self.sessions.begin() as session:
                monitor = await MonitorRepository(session).get_for_update(monitor_id)
                if (monitor is None or monitor_id != job.monitor_id or version != job.url_version
                        or job.exclusion(monitor)
                        or monitor.next_check_at != job.next_check_at):
                    return None
                return await self._approval(session, job)

        transport = _ScheduledTransport(job.monitor_id, job.url_version, current, self.resolver)
        try:
            outcome = await check_http(job.request, transport, utc_now=lambda: as_utc(self.clock()))
        except (UnapprovedOrigin, ForbiddenAddress):
            return "blocked"
        # A deadline spent waiting for local authorization is not endpoint downtime.
        return outcome if transport.authorized.is_set() else "missed"

    async def _record(self, job: Execution, observation: Observation) -> Disposition:
        async with self.sessions.begin() as session:
            monitor = await MonitorRepository(session).get_for_update(job.monitor_id)
            if monitor is None:
                return "absent"
            results = CheckResultRepository(session)
            if await results.get_by_schedule(job.monitor_id, job.config_generation, job.scheduled_at):
                return "duplicate"

            exclusion = job.exclusion(monitor)
            if exclusion is None:
                latest = await results.latest_schedule(job.monitor_id, job.config_generation)
                if (monitor.next_check_at != job.next_check_at
                        or (latest is not None and latest > job.scheduled_at)):
                    return "superseded"
                if isinstance(observation, CheckOutcome):
                    url = await self._approval(session, job)
                    if url is None or _provider_target(url) != parse_target(job.request.url):
                        observation = "blocked"

            fields = (asdict(observation) if isinstance(observation, CheckOutcome)
                      else dict(result=observation, completed_at=as_utc(self.clock())))
            await results.add(CheckResult(
                monitor_id=job.monitor_id, url_version=job.url_version,
                url_snapshot=job.request.url, config_generation=job.config_generation,
                scheduled_at=job.scheduled_at, exclusion_reason=exclusion, **fields,
            ))
            if exclusion:
                return "excluded"
            if isinstance(observation, CheckOutcome):
                await _apply(session, monitor, observation)
                return observation.result
            return observation

    async def _execute(self, monitor_id: int) -> Disposition:
        job = await self._claim(monitor_id)
        if job is None:
            return "not_due"
        if job == "invalid":
            return "invalid"
        try:
            observation = await self._exchange(job)
            return await self._record(job, observation)
        except InvalidURL:
            # Never copy a malformed configuration (possibly credentials) to history.
            return "invalid"
