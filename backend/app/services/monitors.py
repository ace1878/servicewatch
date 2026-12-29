from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import Monitor
from backend.app.repositories._validation import as_utc, validate_url
from backend.app.repositories.incidents import IncidentRepository
from backend.app.repositories.monitors import MonitorRepository


_MAX_INTEGER = 2**31 - 1


def _utc_now() -> datetime:
    return datetime.now(UTC)


class MonitorConflict(ValueError):
    """The current monitor state does not allow the requested change."""


class MonitorService:
    """Use approved URLs inside a caller-owned transaction. Let errors abort it."""

    def __init__(self, session: AsyncSession, *, clock: Callable[[], datetime] = _utc_now) -> None:
        self.session = session
        self.monitors = MonitorRepository(session)
        self.incidents = IncidentRepository(session)
        self.clock = clock

    async def create(self, name: str, approved_url: str, interval_seconds: int = 60) -> Monitor:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Monitor name cannot be blank.")
        if type(interval_seconds) is not int or not 30 <= interval_seconds <= _MAX_INTEGER:
            raise ValueError("Expected a PostgreSQL integer interval of at least 30 seconds.")
        validate_url(approved_url)
        return await self.monitors.create(name, approved_url, interval_seconds)

    async def get_by_id(self, monitor_id: int) -> Monitor | None:
        return await self.monitors.get_by_id(monitor_id)

    async def list_monitors(
        self, *, limit: int = 50, offset: int = 0, include_archived: bool = False,
    ) -> list[Monitor]:
        return await self.monitors.list_monitors(limit=limit, offset=offset, include_archived=include_archived)

    async def configure(self, monitor_id: int, name: str, interval_seconds: int) -> Monitor:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Invalid monitor name.")
        if type(interval_seconds) is not int or not 30 <= interval_seconds <= _MAX_INTEGER:
            raise ValueError("Invalid interval.")
        monitor = await self._editable(monitor_id)
        if (name, interval_seconds) != (monitor.name, monitor.interval_seconds):
            self._advance(monitor)
            monitor.name = name
            if monitor.interval_seconds != interval_seconds:
                monitor.interval_seconds = interval_seconds
                monitor.next_check_at = as_utc(self.clock()) if monitor.lifecycle == "active" else None
            await self.session.flush()
        return monitor

    async def set_lifecycle(self, monitor_id: int, state: str) -> Monitor:
        if state not in ("active", "paused", "archived"):
            raise ValueError("Invalid lifecycle.")
        monitor = await self._editable(monitor_id)
        if state == monitor.lifecycle:
            return monitor
        now = as_utc(self.clock())
        self._advance(monitor)
        monitor.lifecycle = state
        monitor.next_check_at = now if state == "active" else None
        if state == "archived":
            incident = await self.incidents.get_open_for_monitor(monitor_id)
            if incident is not None:
                if now < as_utc(incident.opened_at):
                    raise MonitorConflict("Archive cannot precede incident opening.")
                await self.incidents.close(incident.id, now, "monitor_archived")
        await self.session.flush()
        return monitor

    @staticmethod
    def _advance(monitor: Monitor) -> None:
        if monitor.config_generation >= _MAX_INTEGER:
            raise MonitorConflict("Configuration generation exhausted.")
        monitor.config_generation += 1

    async def _editable(self, monitor_id: int) -> Monitor:
        monitor = await self.monitors.get_for_update(monitor_id)
        if monitor is None or monitor.lifecycle == "archived":
            raise MonitorConflict("Monitor unavailable.")
        return monitor

    async def change_url(self, monitor_id: int, approved_url: str) -> Monitor:
        validate_url(approved_url)
        monitor = await self.monitors.get_for_update(monitor_id)
        if monitor is None:
            raise ValueError("Monitor does not exist.")
        if monitor.lifecycle == "archived":
            raise MonitorConflict("Cannot change an archived monitor.")
        if monitor.url == approved_url:
            return monitor

        changed_at = as_utc(self.clock())
        highest = await self.monitors.highest_url_version(monitor_id)
        version = max(monitor.url_version, highest or 0) + 1
        if version > _MAX_INTEGER or monitor.config_generation >= _MAX_INTEGER:
            raise MonitorConflict("URL version or configuration generation exhausted.")

        incident = await self.incidents.get_open_for_monitor(monitor_id)
        if incident is not None and changed_at < as_utc(incident.opened_at):
            raise MonitorConflict("URL change cannot precede incident opening.")

        await self.monitors.add_url_version(monitor_id, version, approved_url)
        monitor.url = approved_url
        monitor.url_version = version
        monitor.config_generation += 1
        monitor.status = "unknown"
        monitor.consecutive_successes = monitor.consecutive_failures = 0
        monitor.last_valid_check_at = None
        monitor.next_check_at = changed_at if monitor.lifecycle == "active" else None
        await self.session.flush()
        if incident is not None:
            await self.incidents.close(incident.id, changed_at, "url_changed")
        return monitor
