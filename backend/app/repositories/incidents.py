from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import Incident
from backend.app.repositories._validation import as_utc, validate_page, validate_period


class IncidentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, row: Incident) -> Incident:
        self.session.add(row)
        await self.session.flush()
        return row

    async def get_by_id(self, incident_id: int) -> Incident | None:
        return await self.session.get(Incident, incident_id)

    async def get_open_for_monitor(self, monitor_id: int) -> Incident | None:
        query = select(Incident).where(Incident.monitor_id == monitor_id, Incident.closed_at.is_(None))
        return await self.session.scalar(query.execution_options(populate_existing=True))

    async def close(self, incident_id: int, closed_at: datetime, closure_reason: str) -> Incident:
        """Writers must lock the parent monitor first, then refresh the incident."""
        if closure_reason not in ("recovered", "monitor_archived", "url_changed"):
            raise ValueError("Invalid incident closure reason.")
        closed_at = as_utc(closed_at)
        row = await self.session.get(Incident, incident_id, with_for_update=True, populate_existing=True)
        if row is None or row.closed_at is not None:
            raise ValueError("Expected an existing open incident.")
        if closed_at < as_utc(row.opened_at):
            raise ValueError("Closure cannot precede incident opening.")
        row.closed_at = closed_at
        row.closure_reason = closure_reason
        await self.session.flush()
        return row

    async def list_for_monitor(
        self, monitor_id: int, *, url_version: int | None = None,
        start: datetime | None = None, end: datetime | None = None,
        limit: int = 50, offset: int = 0,
    ) -> list[Incident]:
        validate_page(limit, offset)
        validate_period(start, end)
        query = select(Incident).where(Incident.monitor_id == monitor_id)
        if url_version is not None:
            query = query.where(Incident.url_version == url_version)
        if start is not None:
            query = query.where(Incident.opened_at >= start)
        if end is not None:
            query = query.where(Incident.opened_at < end)
        query = query.order_by(Incident.opened_at.desc(), Incident.id.desc())
        return list(await self.session.scalars(query.limit(limit).offset(offset)))
