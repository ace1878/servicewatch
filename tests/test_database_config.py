import json
from pathlib import Path
import socket

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from starlette.types import Receive, Scope, Send

from backend.app.config import Settings
from backend.app.main import app


DATABASE_ENV = "SERVICEWATCH_DATABASE_URL"
USER = "fixture-user"
PASSWORD = "fixture-password"
DATABASE_URL = f"postgresql://{USER}:{PASSWORD}@db.example.invalid:5432/servicewatch"


def test_database_url_defaults_to_none() -> None:
    assert Settings().database_url is None


@pytest.mark.parametrize(
    "url",
    [
        DATABASE_URL,
        "postgresql+psycopg://db.example.invalid/servicewatch",
        "postgresql+asyncpg://[2001:db8::1]:65535/servicewatch",
        "postgresql://db.example.invalid/servicewatch?port=1&sslmode=require",
        "postgresql://fixture%40user:fixture%3A%2F%3F%23%25%20value@db.example.invalid/servicewatch",
    ],
)
def test_valid_database_url_is_preserved(
    monkeypatch: pytest.MonkeyPatch, url: str,
) -> None:
    monkeypatch.setenv(DATABASE_ENV, url)
    secret = Settings().database_url
    assert isinstance(secret, SecretStr)
    assert secret.get_secret_value() == url


def test_database_url_is_loaded_from_dotenv(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(f"{DATABASE_ENV}={DATABASE_URL}\n", encoding="utf-8")
    secret = Settings().database_url
    assert isinstance(secret, SecretStr)
    assert secret.get_secret_value() == DATABASE_URL


def test_database_environment_overrides_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    (tmp_path / ".env").write_text(f"{DATABASE_ENV}={DATABASE_URL}\n", encoding="utf-8")
    override = "postgresql+psycopg://other.example.invalid/other_db"
    monkeypatch.setenv(DATABASE_ENV, override)

    secret = Settings().database_url
    assert isinstance(secret, SecretStr)
    assert secret.get_secret_value() == override


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "not-a-url",
        "postgresql:db.example.invalid/servicewatch",
        "mysql://db.example.invalid/servicewatch",
        "postgresql+other://db.example.invalid/servicewatch",
        "postgresql:///servicewatch",
        "postgresql://db.example.invalid",
        "postgresql://db.example.invalid/",
        "postgresql://db.example.invalid:/servicewatch",
        "postgresql://db.example.invalid:0/servicewatch",
        "postgresql://db.example.invalid:65536/servicewatch",
        "postgresql://db.example.invalid:abc/servicewatch",
        "postgresql://db.example.invalid/servicewatch?port=70000",
        "postgresql://db.example.invalid/servicewatch?port=",
        "postgresql://bad host/servicewatch",
        "postgresql://db.example.invalid/servicewatch#fragment",
        "postgresql://bad%ZZ@db.example.invalid/servicewatch",
    ],
)
def test_bad_database_environment_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, url: str,
) -> None:
    (tmp_path / ".env").write_text(f"{DATABASE_ENV}={DATABASE_URL}\n", encoding="utf-8")
    monkeypatch.setenv(DATABASE_ENV, url)
    with pytest.raises(ValidationError, match="database_url"):
        Settings()


def test_empty_database_dotenv_value_is_invalid(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(f"{DATABASE_ENV}=\n", encoding="utf-8")

    with pytest.raises(ValidationError, match="database_url"):
        Settings()


def test_database_url_is_masked_in_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DATABASE_ENV, DATABASE_URL)
    settings = Settings()
    views = [str(settings), repr(settings), repr(settings.model_dump()), settings.model_dump_json()]
    for view in views:
        assert USER not in view and PASSWORD not in view and DATABASE_URL not in view
    assert settings.model_dump(mode="json")["database_url"] == "**********"


def test_invalid_database_url_prevents_startup_without_exposing_credentials(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    bad_url = DATABASE_URL.replace(":5432", ":70000")
    monkeypatch.setenv(DATABASE_ENV, bad_url)

    with pytest.raises(ValidationError, match="database_url") as error:
        with TestClient(app):
            pytest.fail("Application started despite invalid database settings")

    assert not hasattr(app.state, "settings")
    assert error.value.errors()[0]["input"] == "[redacted]"
    assert json.loads(error.value.json())[0]["input"] == "[redacted]"
    output = capsys.readouterr()
    assert "Application started" not in output.err
    for view in (str(error.value), repr(error.value), repr(error.value.errors()), error.value.json(),
                 output.out, output.err):
        assert bad_url not in view and USER not in view and PASSWORD not in view


@pytest.mark.parametrize("database_url", [None, DATABASE_URL], ids=["unset", "configured"])
def test_health_contract_does_not_need_a_database_connection(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    database_url: str | None,
) -> None:
    def fail_if_network_is_used(*args: object, **kwargs: object) -> None:
        pytest.fail("Application attempted a network lookup or connection")

    if database_url is not None:
        monkeypatch.setenv(DATABASE_ENV, database_url)

    async def guarded_app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "lifespan":
            await app(scope, receive, send)
            return

        # The Windows asyncio self-pipe is set up before the ASGI lifespan.
        with monkeypatch.context() as network:
            network.setattr(socket, "getaddrinfo", fail_if_network_is_used)
            network.setattr(socket, "create_connection", fail_if_network_is_used)
            network.setattr(socket.socket, "connect", fail_if_network_is_used)
            network.setattr(socket.socket, "connect_ex", fail_if_network_is_used)
            await app(scope, receive, send)

    with TestClient(guarded_app) as client:
        response = client.get("/health/live")
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        assert response.json() == {"status": "ok"}

    output = capsys.readouterr()
    assert USER not in output.err and PASSWORD not in output.err
