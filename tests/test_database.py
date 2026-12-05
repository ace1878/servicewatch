import asyncio
import socket
import subprocess
import sys
import traceback
from pathlib import Path
from unittest.mock import patch

import psycopg
import pytest
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import AsyncEngine

from backend.app import database
from backend.app.config import Settings


USER = "fixture-user"
PASSWORD = "fixture-password"
BASE_URL = f"postgresql://{USER}:{PASSWORD}@db.example.invalid/servicewatch"


def test_database_engine_requires_configured_url() -> None:
    with pytest.raises(ValueError, match="Set SERVICEWATCH_DATABASE_URL"):
        database.create_database_engine(Settings())


@pytest.mark.parametrize("scheme", ["postgresql", "postgresql+psycopg", "PostgreSQL"])
def test_create_engine_preserves_url_without_connecting(
    scheme: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_url = (
        f"{scheme}://demo%2540user:demo%3A%2F%3F%23%25%20value"
        "@[2001:db8::1]:5432/service%2Fwatch"
        "?application_name=fixture%20app&options=&host=db1.example.invalid&host=db2.example.invalid"
    )
    settings = Settings(database_url=raw_url)

    def reject_network(*args: object, **kwargs: object) -> None:
        pytest.fail("Engine creation attempted a network lookup or connection")

    with monkeypatch.context() as guard:
        guard.setattr(socket, "getaddrinfo", reject_network)
        guard.setattr(socket, "create_connection", reject_network)
        guard.setattr(socket.socket, "connect", reject_network)
        guard.setattr(socket.socket, "connect_ex", reject_network)
        guard.setattr(psycopg.Connection, "connect", reject_network)
        guard.setattr(psycopg.AsyncConnection, "connect", reject_network)
        engine = database.create_database_engine(settings)

    try:
        assert isinstance(engine, AsyncEngine)
        assert engine.dialect.is_async
        url = engine.url
        assert url.drivername == "postgresql+psycopg"
        assert (url.username, url.password) == ("demo%40user", "demo:/?#% value")
        assert (url.host, url.port, url.database) == ("2001:db8::1", 5432, "service/watch")
        assert dict(url.query) == {
            "application_name": "fixture app",
            "options": "",
            "host": ("db1.example.invalid", "db2.example.invalid"),
        }
        assert settings.database_url is not None
        assert settings.database_url.get_secret_value() == raw_url
    finally:
        asyncio.run(engine.dispose())


def test_engine_decodes_percent_encoded_hostname() -> None:
    raw_url = BASE_URL.replace("db.example.invalid", "db%2Eexample.invalid")
    engine = database.create_database_engine(Settings(database_url=raw_url))
    try:
        assert engine.url.host == "db.example.invalid"
    finally:
        asyncio.run(engine.dispose())


@pytest.mark.parametrize(
    ("raw_url", "message"),
    [
        (BASE_URL.replace("postgresql://", "postgresql+asyncpg://"), "asyncpg driver is not supported"),
        (
            BASE_URL.replace("db.example.invalid", "db1.example.invalid:5432,db2.example.invalid:5433"),
            "Multiple hosts in the database URL authority",
        ),
        (BASE_URL.replace(PASSWORD, PASSWORD + "%FF"), "unsupported structure"),
        (BASE_URL + "?plugin=fixture-plugin", "unsupported structure"),
        (BASE_URL + "?host=db1.example.invalid,db2.example.invalid&port=5432", "unsupported structure"),
    ],
)
def test_unsupported_urls_are_rejected_without_exposing_credentials(raw_url: str, message: str) -> None:
    settings = Settings(database_url=raw_url)
    with pytest.raises(ValueError, match=message) as error:
        database.create_database_engine(settings)

    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert all(value not in str(error.value) for value in (raw_url, USER, PASSWORD))


@pytest.mark.parametrize("operation", ["make_url", "create_async_engine"])
def test_underlying_errors_are_not_exposed(
    operation: str, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str],
) -> None:
    with patch.object(database, operation, side_effect=ArgumentError(f"Sensitive details: {BASE_URL}")):
        with pytest.raises(ValueError, match="unsupported structure") as error:
            database.create_database_engine(Settings(database_url=BASE_URL))

    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    captured = capsys.readouterr()
    for output in ("".join(traceback.format_exception(error.value)), caplog.text, captured.out, captured.err):
        assert all(value not in output for value in (BASE_URL, USER, PASSWORD))


def test_import_creates_no_engine_or_network_connection(tmp_path: Path) -> None:
    script = """\
import os
import sys
from unittest.mock import patch

def reject_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo"}:
        raise AssertionError("Unexpected network activity during import")

def reject_call(*args, **kwargs):
    raise AssertionError("Unexpected engine or database connection during import")

sys.addaudithook(reject_network)
sys.path.insert(0, sys.argv[1])
os.environ["SERVICEWATCH_DATABASE_URL"] = sys.argv[2]

with (
    patch("sqlalchemy.ext.asyncio.create_async_engine", side_effect=reject_call),
    patch("psycopg.Connection.connect", side_effect=reject_call),
    patch("psycopg.AsyncConnection.connect", side_effect=reject_call),
):
    from backend.app import database
    assert callable(database.create_database_engine)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[1]), BASE_URL],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert (result.stdout, result.stderr) == ("", "")
