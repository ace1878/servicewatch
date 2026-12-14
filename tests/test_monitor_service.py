import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import Incident, Monitor
from backend.app.repositories.check_results import CheckResultRepository
from backend.app.repositories.incidents import IncidentRepository
from backend.app.services.monitors import MonitorService


NOW = datetime(2026, 1, 1, tzinfo=UTC)
URL = "https://example.invalid/"
MAX_INT = 2**31 - 1


@pytest.mark.parametrize("repository, column", [
    (CheckResultRepository, "check_results.completed_at"), (IncidentRepository, "incidents.opened_at"),
])
def test_history_query_contract(repository, column):
    session = AsyncMock(spec=AsyncSession)
    repo = repository(session)
    for limit, offset in ((0, 0), (101, 0), (5, -1), (True, 0), (1.0, 0), (1, False), (1, 0.5)):
        with pytest.raises(ValueError):
            asyncio.run(repo.list_for_monitor(1, limit=limit, offset=offset))
    naive = NOW.replace(tzinfo=None)
    for start, end in ((naive, None), (None, naive), (NOW, NOW), (NOW, NOW - timedelta(seconds=1))):
        with pytest.raises(ValueError):
            asyncio.run(repo.list_for_monitor(1, start=start, end=end))
    session.scalars.assert_not_awaited()
    session.scalars.return_value = []
    for limit in (1, 100):
        asyncio.run(repo.list_for_monitor(1, limit=limit, start=NOW, end=NOW + timedelta(days=1)))
        stmt = session.scalars.await_args.args[0]
        sql = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        assert f"{column} >=" in sql and f"{column} < " in sql
        assert f"ORDER BY {column} DESC, {column.split('.')[0]}.id DESC" in sql
        assert f"LIMIT {limit} OFFSET 0" in sql
    session.commit.assert_not_called()
    session.rollback.assert_not_called()


def test_invalid_incident_closure_and_schedule():
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = Incident(opened_at=NOW)
    for when, reason in ((NOW, "other"), (NOW.replace(tzinfo=None), "recovered"),
                         (NOW - timedelta(seconds=1), "monitor_archived")):
        with pytest.raises(ValueError):
            asyncio.run(IncidentRepository(session).close(1, when, reason))
    with pytest.raises(ValueError):
        asyncio.run(CheckResultRepository(session).get_by_schedule(1, 1, NOW.replace(tzinfo=None)))
    session.flush.assert_not_awaited()


@pytest.fixture
def service():
    session = AsyncMock(spec=AsyncSession)
    instance = MonitorService(session, clock=Mock(return_value=NOW))
    yield instance
    session.commit.assert_not_called()
    session.rollback.assert_not_called()


@pytest.mark.parametrize("prefix", [URL, URL + "한" * 600])
def test_url_storage_boundary(service, prefix):
    url = prefix + "x" * (2048 - len(prefix.encode()))
    assert len(url.encode()) == 2048
    asyncio.run(service.create("Example", url, 30))
    assert service.session.add.call_count == 2
    assert all(call.args[0].url == url for call in service.session.add.call_args_list)
    assert service.session.flush.await_count == 2


@pytest.mark.parametrize("url", [None, "", " \t", URL + "\x00", URL + "\ud800",
                                 URL.ljust(2049, "x"), URL + "한" * 675])
def test_reject_bad_urls_without_echo(service, url):
    for method, args in (
        (service.create, ("Example", url)), (service.change_url, (1, url)),
        (service.monitors.create, ("Example", url)), (service.monitors.add_url_version, (1, 2, url)),
    ):
        with pytest.raises(ValueError) as caught:
            asyncio.run(method(*args))
        assert URL not in str(caught.value)
    service.session.add.assert_not_called()
    service.session.scalar.assert_not_called()


@pytest.mark.parametrize("name, seconds", [(" ", 60), ("a", 29), ("a", True), ("a", 60.0), ("a", MAX_INT + 1)])
def test_invalid_creation(service, name, seconds):
    with pytest.raises(ValueError):
        asyncio.run(service.create(name, URL, seconds))
    service.session.add.assert_not_called()


def test_missing_archived_and_same_url(service):
    active = Monitor(url=URL, lifecycle="active", status="down", config_generation=4)
    service.session.scalar.side_effect = [None, Monitor(url=URL, lifecycle="archived"), active]
    for reason in ("does not exist", "archived"):
        with pytest.raises(ValueError, match=reason):
            asyncio.run(service.change_url(1, URL))
    assert asyncio.run(service.change_url(1, URL)) is active
    service.clock.assert_not_called()
    service.session.flush.assert_not_awaited()
    assert (active.status, active.config_generation) == ("down", 4)


@pytest.mark.parametrize("lifecycle", ["active", "paused"])
def test_change_reuses_old_address_at_fresh_version(service, lifecycle):
    target = Monitor(url=URL + "current", lifecycle=lifecycle, url_version=4, config_generation=11,
                     consecutive_successes=2, consecutive_failures=0, last_valid_check_at=NOW, status="up")
    opened = Incident(id=1, opened_at=NOW - timedelta(minutes=1))
    service.session.scalar.side_effect = [target, 8, opened]
    service.session.get.return_value = opened
    changed = asyncio.run(service.change_url(1, URL))
    assert (changed.url_version, changed.url, changed.config_generation) == (9, URL, 12)
    assert (changed.consecutive_successes, changed.consecutive_failures, changed.status) == (0, 0, "unknown")
    assert changed.last_valid_check_at is None and changed.lifecycle == lifecycle
    assert changed.next_check_at == (NOW if lifecycle == "active" else None)
    assert (opened.closed_at, opened.closure_reason) == (NOW, "url_changed")
    assert service.session.add.call_args.args[0].version == 9
    service.clock.assert_called_once_with()


@pytest.mark.parametrize("version, highest, generation", [(1, MAX_INT, 1), (MAX_INT, 1, 1), (1, 1, MAX_INT)])
def test_version_or_generation_exhausted(service, version, highest, generation):
    service.session.scalar.side_effect = [Monitor(url_version=version, config_generation=generation), highest]
    with pytest.raises(ValueError, match="exhausted"):
        asyncio.run(service.change_url(1, URL))
    service.session.add.assert_not_called()


def test_change_before_opening_is_rejected(service):
    service.session.scalar.side_effect = [
        Monitor(url_version=1, config_generation=1), 1, Incident(opened_at=NOW + timedelta(seconds=1)),
    ]
    with pytest.raises(ValueError, match="precede"):
        asyncio.run(service.change_url(1, URL))
    service.session.flush.assert_not_awaited()
