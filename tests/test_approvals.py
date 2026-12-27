"""Local validation and provider boundary tests. No OS name lookup."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.exc import OperationalError

from backend.app.models import Monitor
from backend.app.services.approvals import ApprovalService, approved_url
from test_adapters import loop, run


@pytest.mark.parametrize("mid, version", [
    (True, 1), (1, False), (1.0, 1), (1, 1.0), (0, 1), (1, -1), (2**63, 1), (1, 2**31),
])
def test_invalid_identity_before_sql(run, mid, version):
    session = Mock()
    service = ApprovalService(session)
    for operation in (service.approve, service.revoke, lambda m, v: approved_url(session, m, v)):
        with pytest.raises(ValueError, match="Invalid monitor ID"):
            run(operation(mid, version))
    assert not session.mock_calls


@pytest.mark.parametrize("url", [
    "https://monitor.example.invalid/?private", "https://127.0.0.1/",
    "http://[::1]/", "https://[::ffff:8.8.8.8]/", "http://169.254.169.254/",
])
def test_invalid_stored_destination(run, url):
    session = Mock(scalar=AsyncMock(return_value=Monitor(id=1, url_version=1, lifecycle="active", url=url)))
    with pytest.raises(ValueError, match="cannot be approved") as error:
        run(ApprovalService(session).approve(1, 1))
    assert url not in str(error.value) and error.value.__context__ is None
    session.scalar.return_value = url
    assert run(approved_url(session, 1, 1)) is None
    session.add.assert_not_called()


def test_lookup_failure_sanitized_and_cancellation_propagates(run):
    session = Mock(scalar=AsyncMock(side_effect=OperationalError("private", {}, Exception("private"))))
    with pytest.raises(RuntimeError, match="Approval lookup failed") as error:
        run(approved_url(session, 2**63 - 1, 2**31 - 1))
    assert "private" not in str(error.value) and error.value.__context__ is None
    session.scalar.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        run(approved_url(session, 1, 1))
    session.in_transaction.return_value = False
    with pytest.raises(RuntimeError, match="transaction"):
        run(approved_url(session, 1, 1))
    session.commit.assert_not_called()
