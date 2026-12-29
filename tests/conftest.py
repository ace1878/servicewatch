from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_settings_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SERVICEWATCH_ENV", raising=False)
    monkeypatch.delenv("SERVICEWATCH_LOG_LEVEL", raising=False)
    monkeypatch.delenv("SERVICEWATCH_DATABASE_URL", raising=False)
    monkeypatch.delenv("SERVICEWATCH_MONITORING_ENABLED", raising=False)
    monkeypatch.delenv("SERVICEWATCH_MONITORING_POLL_SECONDS", raising=False)
    monkeypatch.delenv("SERVICEWATCH_ADMIN_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
