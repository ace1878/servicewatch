import logging
import re

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.app.logging_config import application_logging
from backend.app.main import app


LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


@pytest.mark.parametrize("level", LEVELS)
def test_logging_filters_supported_levels(level: str, capsys: pytest.CaptureFixture[str]) -> None:
    with application_logging(level) as logger:
        for candidate in LEVELS:
            logger.log(getattr(logging, candidate), candidate)

    messages = [line.split(" servicewatch ", 1)[1] for line in capsys.readouterr().err.splitlines()]
    assert messages == list(LEVELS[LEVELS.index(level):])


def test_console_log_has_utc_time_level_name_and_message(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with application_logging("INFO") as logger:
        logger.info("example message")

    output = capsys.readouterr()
    assert output.out == ""
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z INFO servicewatch example message\n", output.err
    )


def test_default_lifespan_logs_start_and_stop(capsys: pytest.CaptureFixture[str]) -> None:
    with TestClient(app):
        logger = logging.getLogger("servicewatch")
        assert logger.getEffectiveLevel() == logging.INFO
        logger.debug("debug example")

    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 2
    assert lines[0].endswith(" INFO servicewatch Application started (env=development)")
    assert lines[1].endswith(" INFO servicewatch Application stopped")


def test_repeated_initialization_does_not_duplicate_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with application_logging("INFO") as logger:
        original_handler, = logger.handlers
        with application_logging("INFO") as same_logger:
            assert same_logger is logger
            assert len(logger.handlers) == 1
            logger.info("first")
        assert logger.handlers == [original_handler]
        logger.info("second")

    with application_logging("INFO") as logger:
        assert len(logger.handlers) == 1
        logger.info("third")

    assert [line.rsplit(" ", 1)[-1] for line in capsys.readouterr().err.splitlines()] == [
        "first", "second", "third"
    ]


def test_startup_reapplies_log_level_from_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    logger = logging.getLogger("servicewatch")
    monkeypatch.setenv("SERVICEWATCH_ENV", "production")
    monkeypatch.setenv("SERVICEWATCH_LOG_LEVEL", "WARNING")
    with TestClient(app):
        assert logger.getEffectiveLevel() == logging.WARNING
        logger.info("suppressed")
    assert capsys.readouterr().err == ""

    monkeypatch.setenv("SERVICEWATCH_LOG_LEVEL", "DEBUG")
    with TestClient(app):
        assert logger.getEffectiveLevel() == logging.DEBUG
        logger.debug("enabled")
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 3
    assert lines[0].endswith(" INFO servicewatch Application started (env=production)")
    assert lines[1].endswith(" DEBUG servicewatch enabled")
    assert lines[2].endswith(" INFO servicewatch Application stopped")


def test_logging_preserves_previous_state_and_other_loggers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def state(logger: logging.Logger) -> tuple[int, bool, bool, tuple[logging.Handler, ...]]:
        return logger.level, logger.propagate, logger.disabled, tuple(logger.handlers)

    target = logging.getLogger("servicewatch")
    others = (logging.getLogger(), logging.getLogger("uvicorn"), logging.getLogger("uvicorn.access"))
    before = [state(logger) for logger in others]
    previous_handler = logging.NullHandler()
    monkeypatch.setattr(target, "handlers", [previous_handler])
    previous_state = state(target)
    with application_logging("INFO") as logger:
        assert logger.handlers != [previous_handler]
        assert not logger.propagate
        assert [state(other) for other in others] == before
        logger.warning("isolated")
    assert state(target) == previous_state
    assert [state(other) for other in others] == before
    assert not any(record.name == "servicewatch" for record in caplog.records)


def test_invalid_settings_do_not_configure_or_emit_lifecycle_logs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    logger = logging.getLogger("servicewatch")
    before = logger.level, tuple(logger.handlers), logger.propagate
    monkeypatch.setenv("SERVICEWATCH_LOG_LEVEL", "INVALID")
    with pytest.raises(ValidationError, match="log_level"):
        with TestClient(app):
            pytest.fail("Application started despite invalid settings")

    assert (logger.level, tuple(logger.handlers), logger.propagate) == before
    assert capsys.readouterr().err == ""
