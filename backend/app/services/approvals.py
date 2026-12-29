"""Trusted local operations. The caller authenticates administrators and owns the transaction."""

from datetime import UTC, datetime

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import DestinationApproval
from backend.app.repositories.approvals import ApprovalRepository
from backend.app.repositories.monitors import MonitorRepository
from backend.app.security.ip_policy import ForbiddenAddress, require_public
from backend.app.security.url_policy import InvalidURL, parse_target


class ApprovalConflict(ValueError):
    """The current monitor state does not allow the requested change."""


class ApprovalUnavailable(RuntimeError):
    """Sanitized failure of the backing store."""


def _validate_ids(monitor_id: int, version: int) -> None:
    if (type(monitor_id) is not int or not 0 < monitor_id < 2**63
            or type(version) is not int or not 0 < version < 2**31):
        raise ValueError("Invalid monitor ID or URL version.")


def allowed_target(url: str) -> bool:
    try:
        target = parse_target(url)
        if not isinstance(target.host, str):
            require_public(target.host)
    except (InvalidURL, ForbiddenAddress):
        return False
    return True


async def approved_url(session: AsyncSession, monitor_id: int, url_version: int) -> str | None:
    """Read current state. Scheduled callers already hold the monitor lock."""
    _validate_ids(monitor_id, url_version)
    if not session.in_transaction():
        raise RuntimeError("Approval lookup requires a transaction.")
    try:
        url = await ApprovalRepository(session).current_url(monitor_id, url_version)
    except SQLAlchemyError:
        pass
    else:
        return url if url is not None and allowed_target(url) else None
    raise ApprovalUnavailable("Approval lookup failed.")


class ApprovalService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.monitors = MonitorRepository(session)
        self.grants = ApprovalRepository(session)

    async def granted(self, monitor_id: int, version: int, url: str) -> bool:
        """Stored grant independent of lifecycle. Caller holds the monitor lock."""
        _validate_ids(monitor_id, version)
        grant = await self.grants.get(monitor_id, version)
        return grant is not None and grant.revoked_at is None and grant.url_snapshot == url

    async def approve(self, monitor_id: int, url_version: int) -> bool:
        """Grant the exact active version. Return whether state changed."""
        return await self._change(monitor_id, url_version, approve=True)

    async def revoke(self, monitor_id: int, url_version: int) -> bool:
        """Allow removal even when the current monitor is inactive."""
        return await self._change(monitor_id, url_version, approve=False)

    async def _change(self, monitor_id: int, version: int, *, approve: bool) -> bool:
        _validate_ids(monitor_id, version)
        if not self.session.in_transaction():
            raise RuntimeError("Approval changes require a transaction.")
        try:
            monitor = await self.monitors.get_for_update(monitor_id)
            if monitor is None or monitor.url_version != version:
                raise ApprovalConflict("Missing monitor or stale URL version.")
            if approve and (monitor.lifecycle != "active" or not allowed_target(monitor.url)):
                raise ApprovalConflict("Target cannot be approved.")

            grant = await self.grants.get(monitor_id, version)
            now = datetime.now(UTC)
            if grant is None:
                if not approve:
                    return False
                grant = DestinationApproval(
                    monitor_id=monitor_id, url_version=version, url_snapshot=monitor.url, approved_at=now,
                )
            elif grant.url_snapshot != monitor.url:
                raise RuntimeError("Inconsistent approval identity.")
            elif approve == (grant.revoked_at is None):
                return False
            elif approve:
                grant.approved_at = now
                grant.revoked_at = None
            else:
                grant.revoked_at = max(grant.approved_at, now)
            await self.grants.save(grant)
            return True
        except SQLAlchemyError:
            pass
        raise ApprovalUnavailable("Approval change failed.")
