from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.app.config import Settings
from backend.app.main import app


def test_defaults_when_settings_sources_are_absent() -> None:
    assert Settings().model_dump() == {
        "env": "development", "log_level": "INFO", "database_url": None,
        "monitoring_enabled": False, "monitoring_poll_seconds": 5.0,
    }


@pytest.mark.parametrize(
    ("variable", "field", "value"),
    [
        ("SERVICEWATCH_ENV", "env", "production"),
        ("SERVICEWATCH_LOG_LEVEL", "log_level", "DEBUG"),
    ],
)
def test_environment_overrides_default(
    monkeypatch: pytest.MonkeyPatch, variable: str, field: str, value: str
) -> None:
    monkeypatch.setenv(variable, value)
    assert getattr(Settings(), field) == value


@pytest.mark.parametrize(
    ("variable", "field", "value"),
    [
        ("SERVICEWATCH_ENV", "env", "staging"),
        ("SERVICEWATCH_LOG_LEVEL", "log_level", "info"),
        ("SERVICEWATCH_ENV", "env", ""),
        ("SERVICEWATCH_LOG_LEVEL", "log_level", ""),
    ],
)
def test_invalid_environment_value_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, variable: str, field: str, value: str
) -> None:
    (tmp_path / ".env").write_text(
        "SERVICEWATCH_ENV=test\nSERVICEWATCH_LOG_LEVEL=WARNING\n", encoding="utf-8"
    )
    monkeypatch.setenv(variable, value)

    with pytest.raises(ValidationError) as error:
        Settings()

    assert error.value.errors(include_input=False)[0]["loc"] == (field,)


def test_loads_dotenv_in_working_directory(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "SERVICEWATCH_ENV=test\nSERVICEWATCH_LOG_LEVEL=CRITICAL\n", encoding="utf-8"
    )

    assert Settings().model_dump() == {
        "env": "test", "log_level": "CRITICAL", "database_url": None,
        "monitoring_enabled": False, "monitoring_poll_seconds": 5.0,
    }


def test_does_not_search_parent_for_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("SERVICEWATCH_ENV=production\n", encoding="utf-8")
    child = tmp_path / "child"
    child.mkdir()
    monkeypatch.chdir(child)

    assert Settings().env == "development"


def test_environment_takes_precedence_over_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text(
        "SERVICEWATCH_ENV=test\nSERVICEWATCH_LOG_LEVEL=WARNING\n", encoding="utf-8"
    )
    monkeypatch.setenv("SERVICEWATCH_ENV", "production")

    assert Settings().model_dump() == {
        "env": "production", "log_level": "WARNING", "database_url": None,
        "monitoring_enabled": False, "monitoring_poll_seconds": 5.0,
    }


def test_invalid_dotenv_prevents_application_start(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("SERVICEWATCH_LOG_LEVEL=\n", encoding="utf-8")

    with pytest.raises(ValidationError, match="log_level"):
        with TestClient(app):
            pytest.fail("Application started with invalid settings")

    assert not hasattr(app.state, "settings")


def test_each_startup_loads_fresh_settings_and_keeps_health_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as environment:
        environment.setenv("SERVICEWATCH_ENV", "production")
        with TestClient(app) as client:
            first = app.state.settings
            assert first.env == "production"
            response = client.get("/health/live")
            assert response.status_code == 200
            assert response.headers["content-type"] == "application/json"
            assert response.json() == {"status": "ok"}

    assert not hasattr(app.state, "settings")
    with TestClient(app):
        assert app.state.settings is not first
        assert app.state.settings.env == "development"
