from datetime import UTC, datetime, timedelta, timezone
from secrets import token_hex
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient as Client
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.database import get_database_session
from backend.app.main import app
from backend.app.models import CheckResult, Incident, Monitor, MonitorURLVersion
from backend.app.services.monitors import MonitorService


ROOT = "/api/v1/monitors"
HISTORY = ("/url-versions", "/check-results", "/incidents")
PATHS = ("", "/1", *("/1" + suffix for suffix in HISTORY))
LOCAL = datetime(2026, 1, 1, 9, tzinfo=timezone(timedelta(hours=9)))
STAMP = "2026-01-01T00:00:00Z"
URL = "https://status.invalid/"
MARKER = "synthetic-private-marker"
MAX_ID = 2**63 - 1


def monitor(lifecycle="active"):
    row = Monitor(
        id=1, name="Example", url=URL, interval_seconds=60, lifecycle=lifecycle, status="unknown",
        url_version=3, config_generation=8, consecutive_successes=0, consecutive_failures=0,
        created_at=LOCAL, updated_at=LOCAL, last_valid_check_at=None, next_check_at=None,
    )
    row.private = MARKER
    return row


TOKEN = token_hex(32)


@pytest.fixture(autouse=True)
def authenticated(monkeypatch):
    monkeypatch.setenv("SERVICEWATCH_ADMIN_TOKEN", TOKEN)


def TestClient(application):
    return Client(application, headers={"Authorization": "Bearer " + TOKEN})


@pytest.fixture
def api(monkeypatch):
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = monitor()
    session.scalars.return_value = []
    monkeypatch.setitem(app.dependency_overrides, get_database_session, lambda: session)
    with TestClient(app) as client:
        yield client, session
    for method in (session.commit, session.flush, session.execute, session.scalar):
        method.assert_not_awaited()


@pytest.mark.parametrize("env", ["development", "test"])
def test_monitor_reads(env, monkeypatch):
    monkeypatch.setenv("SERVICEWATCH_ENV", env)
    row = monitor("archived")
    expected = dict(
        id=1, name="Example", url=URL, interval_seconds=60, lifecycle="archived", status="unknown",
        url_version=3, config_generation=8, consecutive_successes=0, consecutive_failures=0,
        created_at=STAMP, updated_at=STAMP, last_valid_check_at=None, next_check_at=None,
    )
    with (
        patch.object(MonitorService, "list_monitors", side_effect=[[], [row]]) as listing,
        patch.object(MonitorService, "get_by_id", return_value=row) as detail,
        TestClient(app) as client,
    ):
        monkeypatch.setitem(app.dependency_overrides, get_database_session, lambda: AsyncMock(spec=AsyncSession))
        assert client.get(ROOT).json() == {"items": [], "limit": 50, "offset": 0}
        listing.assert_awaited_once_with(limit=50, offset=0, include_archived=False)
        page = client.get(ROOT, params={"include_archived": "true", "limit": 1})
        assert page.json() == {"items": [expected], "limit": 1, "offset": 0}
        listing.assert_awaited_with(limit=1, offset=0, include_archived=True)
        response = client.get(ROOT + "/1")
        detail.assert_awaited_once_with(1)
        assert response.status_code == 200 and response.headers["content-type"] == "application/json"
        assert response.json() == expected and type(response.json()["id"]) is int
        assert MARKER not in response.text


def test_histories_and_utc_filters(api):
    client, session = api
    session.get.return_value = monitor("archived")
    common = dict(id=2, monitor_id=1, url_version=3, url_snapshot=URL)
    session.scalars.return_value = [MonitorURLVersion(monitor_id=1, version=3, url=URL, created_at=LOCAL)]
    assert client.get(ROOT + "/1/url-versions").json()["items"] == [
        dict(monitor_id=1, version=3, url=URL, created_at=STAMP),
    ]
    session.scalars.return_value = [CheckResult(
        **common, config_generation=8, scheduled_at=LOCAL, completed_at=LOCAL, result="missed",
        exclusion_reason="config_changed",
    )]
    assert client.get(ROOT + "/1/check-results").json()["items"] == [dict(
        **common, config_generation=8, scheduled_at=STAMP, started_at=None, completed_at=STAMP,
        result="missed", exclusion_reason="config_changed", failure_reason=None, http_status=None,
        response_time_ms=None, elapsed_ms=None,
    )]
    session.scalars.return_value = [Incident(**common, opened_at=LOCAL, cause="dns_error")]
    response = client.get(ROOT + "/1/incidents", params={"start": LOCAL.isoformat(), "end": "2026-01-02T00:00:00Z"})
    assert response.json()["items"] == [
        dict(**common, opened_at=STAMP, cause="dns_error", closed_at=None, closure_reason=None),
    ]
    params = session.scalars.await_args.args[0].compile().params
    assert LOCAL.astimezone(UTC) in params.values()
    assert all(v.tzinfo is UTC for v in params.values() if isinstance(v, datetime))


@pytest.mark.parametrize("path", PATHS[1:])
def test_missing_parent_prevents_history_query(api, path):
    client, session = api
    session.get.return_value = None
    response = client.get(ROOT + path)
    assert response.status_code == 404 and response.json() == {"detail": "Monitor not found."}
    session.scalars.assert_not_awaited()


@pytest.mark.parametrize("path", [PATHS[0], *PATHS[2:]])
def test_empty_page_and_bounds(api, path):
    client, _ = api
    params = {"offset": MAX_ID, "limit": 100}
    if path in PATHS[3:]:
        params["url_version"] = 2**31 - 1
    response = client.get(ROOT + path, params=params)
    assert response.status_code == 200 and response.json() == {"items": [], "limit": 100, "offset": MAX_ID}


@pytest.mark.parametrize("path", [
    "/0", "/-1", "/1.0", "/" + MARKER, f"/{2**63}", "/1/url-versions?offset=-1",
    "?limit=0", "?limit=101", "?limit=1.0", "?limit=x", "?offset=-1", f"?offset={2**63}",
    "?include_archived=maybe", "/1/check-results?url_version=0", f"/1/incidents?url_version={2**31}",
    "/1/incidents?start=2026-01-01", "/1/check-results?end=2026-01-01T12:00:00",
    "/1/check-results?start=1767225600", "/1/incidents?end=" + MARKER,
    "/1/check-results?start=2026-01-01T09:00:00%2B09:00&end=" + STAMP,
    "/1/incidents?start=2026-01-02T00:00:00Z&end=" + STAMP,
])
def test_bad_input_returns_safe_400_before_queries(api, path):
    client, session = api
    response = client.get(ROOT + path)
    assert response.status_code == 400 and response.json() == {"detail": "Invalid request parameters."}
    session.get.assert_not_awaited()
    session.scalars.assert_not_awaited()


def test_missing_database_and_input_precedence():
    with TestClient(app) as client:
        for path in PATHS:
            response = client.get(ROOT + path)
            assert response.status_code == 503 and response.json() == {"detail": "Database is not configured."}
        assert client.get(ROOT + "/0").status_code == 400
        assert client.get(ROOT + "?limit=101").status_code == 400


def test_database_exception_closes_session_and_hides_details(capsys):
    session = AsyncMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    session.get.side_effect = SQLAlchemyError("SELECT " + MARKER)
    with TestClient(app) as client:
        app.state.database_session_factory = lambda: session
        response = client.get(ROOT + "/1")
        assert response.status_code == 503 and response.json() == {"detail": "Database operation failed."}
        session.__aexit__.assert_awaited_once()
    assert MARKER not in capsys.readouterr().err


def test_internal_failures_are_not_request_errors(api):
    client, session = api
    bad = monitor()
    bad.created_at = LOCAL.replace(tzinfo=None)
    session.get.side_effect = [bad, ValueError("password=" + MARKER), RuntimeError(MARKER)]
    for _ in range(3):
        response = client.get(ROOT + "/1")
        assert response.status_code == 500 and response.json() == {"detail": "Internal server error."}


def test_production_denies_before_session_or_service(monkeypatch):
    monkeypatch.setenv("SERVICEWATCH_ENV", "production")
    with TestClient(app) as client, patch("backend.app.api.monitors.MonitorService") as service:
        factory = Mock(side_effect=AssertionError("Unexpected session"))
        app.state.database_session_factory = factory
        for path in PATHS:
            response = client.get(ROOT + path + "?env=test&limit=0", headers={"X-Environment": "test"})
            assert response.status_code == 404 and response.json() == {"detail": "Not Found"}
        assert client.get("/health/live").json() == {"status": "ok"}
        assert client.get("/openapi.json").status_code == 200
        service.assert_not_called()
        factory.assert_not_called()


def test_no_lifespan_or_untrusted_settings_fail_closed(monkeypatch):
    client = TestClient(app)
    assert client.get(ROOT).status_code == 404
    monkeypatch.setattr(app.state, "settings", SimpleNamespace(env="test"), raising=False)
    assert client.get(ROOT).status_code == 404


def test_only_get_is_available(api):
    client, _ = api
    for path in PATHS:
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            expected = 400 if method == "POST" and path == "" else 405
            assert client.request(method, ROOT + path).status_code == expected


def test_openapi_contract_without_database(monkeypatch):
    monkeypatch.setattr(app, "openapi_schema", None)
    with patch("backend.app.main.create_database_engine") as build, TestClient(app) as client:
        assert client.get("/docs").status_code == 200
        paths = client.get("/openapi.json").json()["paths"]
        build.assert_not_called()
    assert "/health/live" in paths
    original = {ROOT + p.replace("/1", "/{monitor_id}") for p in PATHS}
    additions = {ROOT + "/{monitor_id}/" + part for part in ("configuration", "url", "lifecycle", "approval")}
    assert {p for p in paths if p.startswith("/api/")} == original | additions
    for path, methods in paths.items():
        if path == "/health/ready":
            assert set(methods) == {"get"} and "503" in methods["get"]["responses"]
            continue
        if path == "/health/live":
            continue
        if path in additions:
            assert set(methods) == ({"get", "put"} if path.endswith("/approval") else {"put"})
            continue
        assert set(methods) == ({"get", "post"} if path == ROOT else {"get"})
        operation = methods["get"]
        responses = operation["responses"]
        assert {"200", "400", "404", "503", "500"} <= responses.keys() and "422" not in responses
        assert "$ref" in responses["200"]["content"]["application/json"]["schema"]
        params = {p["name"]: p["schema"] for p in operation["parameters"]}
        if path != ROOT:
            assert params["monitor_id"]["minimum"] == 1 and params["monitor_id"]["maximum"] == MAX_ID
        if not path.endswith("}"):
            assert params["limit"]["default"] == 50 and params["limit"]["maximum"] == 100
            assert params["offset"]["default"] == 0 and params["offset"]["maximum"] == MAX_ID
        if "start" in params:
            assert params["start"]["anyOf"][0]["format"] == "date-time"
            assert params["url_version"]["anyOf"][0]["maximum"] == 2**31 - 1
