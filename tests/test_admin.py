from secrets import token_hex
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.app.config import Settings
from sqlalchemy.exc import SQLAlchemyError

from backend.app.database import get_database_session
from backend.app.main import app
from test_monitor_api import ROOT, TOKEN, monitor


def test_config_redaction():
    token = token_hex(32)
    settings = Settings(admin_token=token)
    assert token not in repr(settings) + str(settings) + settings.model_dump_json()
    assert "admin_token" not in settings.model_dump()
    for bad in ("", "a" * 64, token[:32] * 2, token + " ", token.upper(), token[:63], 123):
        with pytest.raises(ValidationError) as error:
            Settings(admin_token=bad)
        assert error.value.errors()[0]["input"] == "[redacted]"
        assert token not in str(error.value)


def test_default_deny():
    with TestClient(app) as client:
        assert client.get("/health/live").json() == {"status": "ok"}
        assert client.get(ROOT, headers={"Authorization": "Bearer " + token_hex(32)}).status_code == 401


def test_all_routes_before_body_and_session(monkeypatch, capsys, caplog):
    token = token_hex(32)
    monkeypatch.setenv("SERVICEWATCH_ADMIN_TOKEN", token)
    with TestClient(app) as client:
        factory = Mock(side_effect=AssertionError)
        app.state.database_session_factory = factory
        schema = client.get("/openapi.json")
        assert token not in schema.text + client.get("/docs").text
        routes = [(method, path.replace("{monitor_id}", "1")) for path, methods in
                  schema.json()["paths"].items() if path.startswith(ROOT) for method, op in methods.items()
                  if op["security"] == [{"HTTPBearer": []}]]
        assert len(routes) == 11
        for method, path in routes:
            response = client.request(method, path, content=b"{", headers={"Content-Type": "application/json"})
            assert response.status_code == 401
            assert response.headers["www-authenticate"] == "Bearer"
        valid = "Bearer " + token
        for value in ("", "Bearer", "Bearer ", "Basic " + token, "Bearer  " + token,
                      "Bearer\t" + token, valid + " ", valid + ", " + valid, valid[:-1], valid + "0"):
            assert client.get(ROOT, headers={"Authorization": value}).status_code == 401
        for second in (valid, "Bearer wrong"):
            assert client.get(ROOT, headers=[("authorization", valid), ("Authorization", second)]).status_code == 401
        response = client.post(ROOT, params={"token": token}, json={"token": token},
                               headers={"Cookie": "token=" + token, "X-API-Key": token})
        assert response.status_code == 401 and token not in response.text
        factory.assert_not_called()
        app.state.database_session_factory = None
        assert client.get(ROOT, headers={"Authorization": valid}).status_code == 503
    captured = capsys.readouterr()
    assert token not in captured.out + captured.err + caplog.text


@pytest.mark.parametrize("path,body", [
    ("", {"name": "x", "url": "https://127.0.0.1"}),
    ("", {"name": "x", "url": "https://bad.invalid/?secret"}),
    ("", {"name": " ", "url": "https://test.invalid"}),
    ("/1/configuration", {"name": "x", "interval_seconds": True}),
    ("/1/configuration", {"name": "x", "interval_seconds": 29}),
    ("/1/url", {"url": "https://[::1]"}),
    ("/1/lifecycle", {"lifecycle": "deleted"}),
    ("/1/approval", {"url_version": True, "approved": True}),
    ("/1/approval", {"url_version": 1, "approved": 1}),
    ("/1/approval", {"url_version": 2**31, "approved": True}),
    ("/0/approval", {"url_version": 1, "approved": True}),
])
def test_rejected_mutation(path, body, monkeypatch):
    monkeypatch.setenv("SERVICEWATCH_ADMIN_TOKEN", TOKEN)
    session = Mock()
    monkeypatch.setitem(app.dependency_overrides, get_database_session, lambda: session)
    with TestClient(app, headers={"Authorization": "Bearer " + TOKEN}) as client:
        response = client.request("PUT" if path else "POST", ROOT + path, json=body)
        assert response.status_code == 400 and "secret" not in response.text
        session.begin.assert_not_called()


def test_forbidden_stored_literal(monkeypatch):
    monkeypatch.setenv("SERVICEWATCH_ADMIN_TOKEN", TOKEN)
    session = MagicMock()
    row = monitor()
    row.url = "http://127.0.0.1/"
    session.scalar = AsyncMock(return_value=row)
    monkeypatch.setitem(app.dependency_overrides, get_database_session, lambda: session)
    with TestClient(app, headers={"Authorization": "Bearer " + TOKEN}) as client:
        result = client.put(ROOT + "/1/approval", json={"approved": True, "url_version": 3})
        assert result.status_code == 409
        session.add.assert_not_called()
        session.begin.return_value.__aexit__.assert_awaited_once()


def test_commit_rejected_before_success(monkeypatch, capsys):
    monkeypatch.setenv("SERVICEWATCH_ADMIN_TOKEN", TOKEN)
    session = MagicMock()
    session.scalar = AsyncMock(return_value=monitor())
    session.refresh = AsyncMock()
    session.begin.return_value.__aexit__.side_effect = SQLAlchemyError("private-sql")
    monkeypatch.setitem(app.dependency_overrides, get_database_session, lambda: session)
    with TestClient(app, headers={"Authorization": "Bearer " + TOKEN}) as client:
        result = client.put(ROOT + "/1/lifecycle", json={"lifecycle": "active"})
        assert result.status_code == 503
        assert "private-sql" not in result.text + capsys.readouterr().err
        session.refresh.assert_awaited_once()


def test_server_fields(monkeypatch):
    session = Mock()
    monkeypatch.setenv("SERVICEWATCH_ADMIN_TOKEN", TOKEN)
    monkeypatch.setitem(app.dependency_overrides, get_database_session, lambda: session)
    with TestClient(app, headers={"Authorization": "Bearer " + TOKEN}) as client:
        for key in ("status", "config_generation", "url_version", "next_check_at",
                    "consecutive_failures", "incident", "approved", "id"):
            assert client.post(ROOT, json={"name": "x", "url": "https://test.invalid", key: 1}).status_code == 400
        session.begin.assert_not_called()
