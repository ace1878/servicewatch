from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import DestinationApproval, Monitor


class ApprovalRepository:
    """The caller locks the monitor before changing its grant."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def current_url(self, monitor_id: int, version: int) -> str | None:
        grant = DestinationApproval
        return await self.session.scalar(
            select(grant.url_snapshot).join(Monitor, Monitor.id == grant.monitor_id).where(
                Monitor.id == monitor_id, Monitor.lifecycle == "active",
                Monitor.url_version == version, grant.url_version == Monitor.url_version,
                grant.url_snapshot == Monitor.url, grant.revoked_at.is_(None),
            )
        )

    async def get(self, monitor_id: int, version: int) -> DestinationApproval | None:
        return await self.session.get(DestinationApproval, (monitor_id, version), populate_existing=True)

    async def save(self, grant: DestinationApproval) -> None:
        self.session.add(grant)
        await self.session.flush()
