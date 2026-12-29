"""Read the existing 0004 migration fixtures through the real ASGI app."""

from secrets import token_hex
from datetime import UTC, datetime, timedelta

from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from backend.app.main import app, lifespan
from backend.app.models import CheckResult, Incident, Monitor, MonitorURLVersion
from monitor_scenarios import CHANGE, START, snapshot


ROOT = "/api/v1/monitors"


def public_row(row):
    return {
        key: value.astimezone(UTC).isoformat().replace("+00:00", "Z") if isinstance(value, datetime) else value
        for key, value in row._mapping.items()
    }


async def verify_monitor_api(engine: AsyncEngine, dsn: str, monkeypatch) -> None:
    sessions = async_sessionmaker(engine)
    before = await snapshot(sessions)
    monitors = before[Monitor]
    assert {m.lifecycle for m in monitors} == {"active", "paused", "archived"}
    assert {r.result for r in before[CheckResult]} == {"success", "failure", "blocked", "missed"}
    assert any(r.exclusion_reason for r in before[CheckResult])
    assert {None, "url_changed"} <= {i.closure_reason for i in before[Incident]}

    statements, opened = [], []

    def record(conn, cursor, statement, params, context, many):
        statements.append(statement.upper().split())

    with monkeypatch.context() as scoped:
        token = token_hex(32)
        scoped.setenv("SERVICEWATCH_ADMIN_TOKEN", token)
        scoped.setenv("SERVICEWATCH_ENV", "test")
        scoped.setenv("SERVICEWATCH_DATABASE_URL", dsn + "&options=-c%20timezone%3DAsia%2FSeoul")
        async with lifespan(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            client.headers["Authorization"] = "Bearer " + token
            factory = app.state.database_session_factory
            api_engine = factory.kw["bind"]
            async with api_engine.connect() as conn:
                assert await conn.scalar(text("SHOW TimeZone")) == "Asia/Seoul"
                assert (await conn.scalar(text("SELECT now()"))).utcoffset() == timedelta(hours=9)

            def track_session():
                session = factory()
                opened.append(session)
                return session

            app.state.database_session_factory = track_session
            event.listen(api_engine.sync_engine, "before_cursor_execute", record)

            async def get(path="", *, status=200, **params):
                count = len(opened)
                response = await client.get(ROOT + path, params=params)
                assert response.status_code == status
                assert len(opened) == count + 1 and not opened[-1].in_transaction()
                assert api_engine.pool.checkedout() == 0
                return response.json()

            try:
                visible = [public_row(m) for m in monitors if m.lifecycle != "archived"]
                assert await get() == {"items": visible, "limit": 50, "offset": 0}
                assert (await get(include_archived=True))["items"] == [public_row(m) for m in monitors]
                assert (await get(limit=1, offset=1))["items"] == visible[1:2]
                assert (await get(offset=2**63 - 1))["items"] == []
                assert await get("/9223372036854775807", status=404) == {"detail": "Monitor not found."}
                for monitor in monitors:
                    path = f"/{monitor.id}"
                    assert await get(path) == public_row(monitor)
                    versions = [public_row(v) for v in before[MonitorURLVersion] if v.monitor_id == monitor.id]
                    assert (await get(path + "/url-versions"))["items"] == versions
                    for model, suffix, field in (
                        (CheckResult, "/check-results", "completed_at"), (Incident, "/incidents", "opened_at"),
                    ):
                        rows = sorted(
                            (r for r in before[model] if r.monitor_id == monitor.id),
                            key=lambda r: (getattr(r, field), r.id), reverse=True,
                        )
                        assert (await get(path + suffix))["items"] == [public_row(r) for r in rows]
                        if monitor.name == "Change":
                            assert len(rows) == 3 and getattr(rows[0], field) == CHANGE
                            assert getattr(rows[1], field) == getattr(rows[2], field) == START
                            tied = [public_row(r) for r in rows[1:]]
                            assert (await get(path + suffix, url_version=1))["items"] == tied
                            assert (await get(path + suffix, url_version=99))["items"] == []
                            period = await get(path + suffix, start="2026-01-01T09:00:00+09:00", end=CHANGE.isoformat())
                            assert period["items"] == tied
                            assert (await get(path + suffix, limit=1, offset=2))["items"] == tied[1:]
                assert any(m.name == "Change" for m in monitors)
                assert len(set(opened)) == len(opened)
                assert statements and all(
                    words[0] == "SELECT" and "FOR" not in words and "COUNT(" not in " ".join(words)
                    for words in statements
                )
            finally:
                event.remove(api_engine.sync_engine, "before_cursor_execute", record)
                app.state.database_session_factory = factory

    assert await snapshot(sessions) == before
    print(f"Monitoring API | {len(opened)} independent ASGI sessions | {len(statements)} SELECTs only | "
          "no DML, row locks or COUNT | pool returned | Asia/Seoul to UTC | four tables unchanged")
    print("All five GETs matched database rows. Verified archived access, version gaps, exclusions, "
          "open and closed incidents, [start, end), ties, pagination, empty pages and 404.")
