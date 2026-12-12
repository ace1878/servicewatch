from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import Monitor, MonitorURLVersion


def _validate_page(limit: int, offset: int) -> None:
    if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
        raise ValueError("Expected an integer limit from 1 to 100 and a nonnegative integer offset.")


class MonitorRepository:
    """The caller supplies the session and owns commit and rollback."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, name: str, url: str, interval_seconds: int = 60) -> Monitor:
        """Insert an already approved URL and its first version in one transaction."""
        monitor = Monitor(name=name, url=url, interval_seconds=interval_seconds)
        self.session.add(monitor)
        # The current URL foreign key is checked at commit, after both flushes.
        await self.session.flush()
        self.session.add(MonitorURLVersion(monitor_id=monitor.id, version=monitor.url_version, url=url))
        await self.session.flush()
        return monitor

    async def get_by_id(self, monitor_id: int) -> Monitor | None:
        return await self.session.get(Monitor, monitor_id)

    async def list_monitors(
        self, *, limit: int = 50, offset: int = 0, include_archived: bool = False,
    ) -> list[Monitor]:
        _validate_page(limit, offset)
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
        _validate_page(limit, offset)
        query = (
            select(MonitorURLVersion)
            .where(MonitorURLVersion.monitor_id == monitor_id)
            .order_by(MonitorURLVersion.version)
            .limit(limit).offset(offset)
        )
        return list(await self.session.scalars(query))
