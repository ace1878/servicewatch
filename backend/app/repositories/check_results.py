from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import CheckResult
from backend.app.repositories._validation import as_utc, validate_page, validate_period


class CheckResultRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, row: CheckResult) -> CheckResult:
        self.session.add(row)
        await self.session.flush()
        return row

    async def get_by_id(self, result_id: int) -> CheckResult | None:
        return await self.session.get(CheckResult, result_id)

    async def latest_schedule(self, monitor_id: int, config_generation: int) -> datetime | None:
        return await self.session.scalar(select(CheckResult.scheduled_at).where(
            CheckResult.monitor_id == monitor_id,
            CheckResult.config_generation == config_generation,
        ).order_by(CheckResult.scheduled_at.desc()).limit(1))

    async def get_by_schedule(
        self, monitor_id: int, config_generation: int, scheduled_at: datetime,
    ) -> CheckResult | None:
        return await self.session.scalar(select(CheckResult).where(
            CheckResult.monitor_id == monitor_id,
            CheckResult.config_generation == config_generation,
            CheckResult.scheduled_at == as_utc(scheduled_at),
        ))

    async def list_for_monitor(
        self, monitor_id: int, *, url_version: int | None = None,
        start: datetime | None = None, end: datetime | None = None,
        limit: int = 50, offset: int = 0,
    ) -> list[CheckResult]:
        validate_page(limit, offset)
        validate_period(start, end)
        query = select(CheckResult).where(CheckResult.monitor_id == monitor_id)
        if url_version is not None:
            query = query.where(CheckResult.url_version == url_version)
        if start is not None:
            query = query.where(CheckResult.completed_at >= start)
        if end is not None:
            query = query.where(CheckResult.completed_at < end)
        query = query.order_by(CheckResult.completed_at.desc(), CheckResult.id.desc())
        return list(await self.session.scalars(query.limit(limit).offset(offset)))
