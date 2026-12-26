from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import Monitor, MonitorURLVersion
from backend.app.repositories._validation import validate_page, validate_url


class MonitorRepository:
    """The caller supplies the session and owns commit and rollback."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, name: str, url: str, interval_seconds: int = 60) -> Monitor:
        """Insert an already approved URL and its first version in one transaction."""
        validate_url(url)
        monitor = Monitor(name=name, url=url, interval_seconds=interval_seconds)
        self.session.add(monitor)
        # The current URL foreign key is checked at commit, after both flushes.
        await self.session.flush()
        await self.add_url_version(monitor.id, monitor.url_version, url)
        return monitor

    async def get_by_id(self, monitor_id: int) -> Monitor | None:
        return await self.session.get(Monitor, monitor_id)

    async def due_ids(self, now: datetime, exclude: set[int], limit: int) -> list[int]:
        """Discovery only. The worker must refresh under the monitor lock."""
        validate_page(limit, 0)
        due = func.coalesce(Monitor.next_check_at, Monitor.created_at)
        query = select(Monitor.id).where(
            Monitor.lifecycle == "active", due <= now, Monitor.id.not_in(exclude),
        ).order_by(due, Monitor.id).limit(limit)
        return list(await self.session.scalars(query))

    async def list_monitors(
        self, *, limit: int = 50, offset: int = 0, include_archived: bool = False,
    ) -> list[Monitor]:
        validate_page(limit, offset)
        query = select(Monitor)
        if not include_archived:
            query = query.where(Monitor.lifecycle != "archived")
        return list(await self.session.scalars(query.order_by(Monitor.id).limit(limit).offset(offset)))

    async def get_for_update(self, monitor_id: int) -> Monitor | None:
        """Refresh cached state under a row lock held until the caller ends the transaction."""
        query = select(Monitor).where(Monitor.id == monitor_id).with_for_update()
        return await self.session.scalar(query.execution_options(populate_existing=True))

    async def get_url_version(self, monitor_id: int, version: int) -> MonitorURLVersion | None:
        return await self.session.get(MonitorURLVersion, (monitor_id, version))

    async def list_url_versions(
        self, monitor_id: int, *, limit: int = 50, offset: int = 0,
    ) -> list[MonitorURLVersion]:
        validate_page(limit, offset)
        query = (
            select(MonitorURLVersion)
            .where(MonitorURLVersion.monitor_id == monitor_id)
            .order_by(MonitorURLVersion.version)
            .limit(limit).offset(offset)
        )
        return list(await self.session.scalars(query))

    async def highest_url_version(self, monitor_id: int) -> int | None:
        query = select(func.max(MonitorURLVersion.version)).where(MonitorURLVersion.monitor_id == monitor_id)
        return await self.session.scalar(query)

    async def add_url_version(self, monitor_id: int, version: int, url: str) -> MonitorURLVersion:
        """Caller must own the new monitor or hold its row lock."""
        validate_url(url)
        row = MonitorURLVersion(monitor_id=monitor_id, version=version, url=url)
        self.session.add(row)
        await self.session.flush()
        return row
