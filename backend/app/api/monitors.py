from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from backend.app.api.errors import MonitoringRoute, RESPONSES
from backend.app.database import DatabaseSession
from backend.app.models import Monitor
from backend.app.repositories.check_results import CheckResultRepository
from backend.app.repositories.incidents import IncidentRepository
from backend.app.repositories.monitors import MonitorRepository
from backend.app.schemas.monitoring import (
    CheckResultResponse, HistoryQuery, IncidentResponse, MonitorID, MonitorQuery,
    MonitorResponse, MonitorURLVersionResponse, Page, Pagination,
)
from backend.app.services.monitors import MonitorService


router = APIRouter(
    prefix="/api/v1/monitors", tags=["Monitoring (development/test only)"],
    route_class=MonitoringRoute, responses=RESPONSES,
)


async def _monitor(session: DatabaseSession, monitor_id: int) -> Monitor:
    row = await MonitorService(session).get_by_id(monitor_id)
    if row is None:
        raise HTTPException(404, "Monitor not found.")
    return row


@router.get("", response_model=Page[MonitorResponse])
async def list_monitors(session: DatabaseSession, query: Annotated[MonitorQuery, Query()]):
    """List monitors by ascending ID. Archived monitors are excluded by default."""
    rows = await MonitorService(session).list_monitors(**query.model_dump())
    return Page[MonitorResponse](items=rows, limit=query.limit, offset=query.offset)


@router.get("/{monitor_id}", response_model=MonitorResponse)
async def get_monitor(monitor_id: MonitorID, session: DatabaseSession):
    """Get one monitor by ID, including archived monitors."""
    return MonitorResponse.model_validate(await _monitor(session, monitor_id))


@router.get("/{monitor_id}/url-versions", response_model=Page[MonitorURLVersionResponse])
async def list_url_versions(
    monitor_id: MonitorID, session: DatabaseSession, query: Annotated[Pagination, Query()],
):
    """List URL history by ascending version. Gaps are allowed."""
    await _monitor(session, monitor_id)
    rows = await MonitorRepository(session).list_url_versions(monitor_id, **query.model_dump())
    return Page[MonitorURLVersionResponse](items=rows, limit=query.limit, offset=query.offset)


@router.get("/{monitor_id}/check-results", response_model=Page[CheckResultResponse])
async def list_check_results(
    monitor_id: MonitorID, session: DatabaseSession, query: Annotated[HistoryQuery, Query()],
):
    """List all outcomes in [start, end) by completed_at DESC, id DESC. Times are returned in UTC."""
    await _monitor(session, monitor_id)
    rows = await CheckResultRepository(session).list_for_monitor(monitor_id, **query.model_dump())
    return Page[CheckResultResponse](items=rows, limit=query.limit, offset=query.offset)


@router.get("/{monitor_id}/incidents", response_model=Page[IncidentResponse])
async def list_incidents(
    monitor_id: MonitorID, session: DatabaseSession, query: Annotated[HistoryQuery, Query()],
):
    """List open and closed incidents starting in [start, end) by opened_at DESC, id DESC in UTC."""
    await _monitor(session, monitor_id)
    rows = await IncidentRepository(session).list_for_monitor(monitor_id, **query.model_dump())
    return Page[IncidentResponse](items=rows, limit=query.limit, offset=query.offset)
