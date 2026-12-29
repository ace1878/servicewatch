from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Security
from fastapi.security import HTTPBearer

from backend.app.api.errors import MonitoringRoute, RESPONSES
from backend.app.database import DatabaseSession
from backend.app.models import Monitor
from backend.app.repositories.check_results import CheckResultRepository
from backend.app.repositories.incidents import IncidentRepository
from backend.app.repositories.monitors import MonitorRepository
from backend.app.schemas.monitoring import (
    Approval, ApprovalState, Configuration, CreateMonitor, Lifecycle, Target,
    CheckResultResponse, HistoryQuery, IncidentResponse, MonitorID, MonitorQuery,
    MonitorResponse, MonitorURLVersionResponse, Page, Pagination,
)
from backend.app.services.approvals import ApprovalConflict, ApprovalService, ApprovalUnavailable, allowed_target, approved_url
from backend.app.services.monitors import MonitorConflict, MonitorService


router = APIRouter(
    prefix="/api/v1/monitors", tags=["Monitoring (development/test only)"],
    # MonitoringRoute authenticates the raw headers before parsing any body.
    dependencies=[Security(HTTPBearer(auto_error=False))],
    route_class=MonitoringRoute, responses=RESPONSES,
)


async def _monitor(session: DatabaseSession, monitor_id: int) -> Monitor:
    row = await MonitorService(session).get_by_id(monitor_id)
    if row is None:
        raise HTTPException(404, "Monitor not found.")
    return row


@asynccontextmanager
async def _transaction(session, monitor_id):
    try:
        async with session.begin():
            row = await MonitorRepository(session).get_for_update(monitor_id)
            if row is None:
                raise HTTPException(404, "Monitor not found.")
            yield row
    except ApprovalUnavailable:
        raise HTTPException(503, "Database operation failed.") from None
    except (MonitorConflict, ApprovalConflict):
        raise HTTPException(409, "Monitor state conflict.") from None


async def _response(session, row):
    await session.refresh(row)
    return MonitorResponse.model_validate(row)


@router.post("", status_code=201)
async def create_monitor(body: CreateMonitor, session: DatabaseSession) -> MonitorResponse:
    if not allowed_target(body.url):
        raise HTTPException(400)
    async with session.begin():
        row = await MonitorService(session).create(body.name, body.url, body.interval_seconds)
        return await _response(session, row)


@router.put("/{monitor_id}/configuration")
async def configure(monitor_id: MonitorID, body: Configuration, session: DatabaseSession) -> MonitorResponse:
    async with _transaction(session, monitor_id):
        row = await MonitorService(session).configure(monitor_id, body.name, body.interval_seconds)
        return await _response(session, row)


@router.put("/{monitor_id}/url")
async def change_url(monitor_id: MonitorID, body: Target, session: DatabaseSession) -> MonitorResponse:
    if not allowed_target(body.url):
        raise HTTPException(400)
    async with _transaction(session, monitor_id):
        row = await MonitorService(session).change_url(monitor_id, body.url)
        return await _response(session, row)


@router.put("/{monitor_id}/lifecycle")
async def lifecycle(monitor_id: MonitorID, body: Lifecycle, session: DatabaseSession) -> MonitorResponse:
    async with _transaction(session, monitor_id):
        row = await MonitorService(session).set_lifecycle(monitor_id, body.lifecycle)
        return await _response(session, row)


async def _state(session, row):
    return ApprovalState(
        url_version=row.url_version,
        approved=await ApprovalService(session).granted(row.id, row.url_version, row.url),
        effective=await approved_url(session, row.id, row.url_version) is not None,
    )


@router.get("/{monitor_id}/approval")
async def approval(monitor_id: MonitorID, session: DatabaseSession) -> ApprovalState:
    async with _transaction(session, monitor_id) as row:
        return await _state(session, row)


@router.put("/{monitor_id}/approval")
async def set_approval(monitor_id: MonitorID, body: Approval, session: DatabaseSession) -> ApprovalState:
    async with _transaction(session, monitor_id) as row:
        admin = ApprovalService(session)
        change = admin.approve if body.approved else admin.revoke
        await change(monitor_id, body.url_version)
        return await _state(session, row)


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
