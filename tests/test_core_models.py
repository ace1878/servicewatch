from io import StringIO
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import BigInteger, DateTime, Integer, SmallInteger, Text
from sqlalchemy.orm import configure_mappers

from backend.app.models import Base, CheckResult, Incident, Monitor, MonitorURLVersion


def test_core_models_share_metadata_and_column_types() -> None:
    definitions = {
        Monitor: (
            "created_at updated_at last_valid_check_at next_check_at",
            "name url lifecycle status",
            "interval_seconds url_version config_generation consecutive_successes consecutive_failures",
        ),
        CheckResult: (
            "scheduled_at started_at completed_at",
            "url_snapshot result failure_reason exclusion_reason",
            "url_version config_generation response_time_ms elapsed_ms",
        ),
        Incident: ("opened_at closed_at", "url_snapshot cause closure_reason", "url_version"),
    }
    for model, (timestamps, strings, integers) in definitions.items():
        table = model.__table__
        expected = {"id": BigInteger}
        if model is not Monitor:
            expected["monitor_id"] = BigInteger
        if model is CheckResult:
            expected["http_status"] = SmallInteger
        expected.update(dict.fromkeys(timestamps.split(), DateTime))
        expected.update(dict.fromkeys(strings.split(), Text))
        expected.update(dict.fromkeys(integers.split(), Integer))
        assert table.metadata is Base.metadata
        assert {col.name: type(col.type) for col in table.c} == expected
        assert table.c.id.primary_key and table.c.id.identity is not None
        assert all(table.c[name].type.timezone for name in timestamps.split())


def test_version_metadata_and_snapshot_references() -> None:
    table = MonitorURLVersion.__table__
    assert table.metadata is Base.metadata
    assert list(table.primary_key.columns.keys()) == ["monitor_id", "version"]
    assert {col.name: type(col.type) for col in table.columns} == {
        "monitor_id": BigInteger, "version": Integer, "url": Text, "created_at": DateTime,
    }
    assert all(not col.nullable for col in table.columns)
    assert table.c.created_at.type.timezone and str(table.c.created_at.server_default.arg) == "now()"
    for model in (Monitor, CheckResult, Incident):
        (key,) = (fk for fk in model.__table__.foreign_key_constraints if fk.referred_table is table)
        assert [item.column.name for item in key.elements] == ["monitor_id", "version", "url"]
        if model is Monitor:
            assert list(key.column_keys) == ["id", "url_version", "url"]
            assert key.use_alter and key.deferrable and key.initially == "DEFERRED"
            assert key.ondelete == "NO ACTION"
        else:
            assert list(key.column_keys) == ["monitor_id", "url_version", "url_snapshot"]
            assert key.ondelete == "RESTRICT"


def test_monitor_defaults_and_nullable_columns() -> None:
    monitor = Monitor.__table__
    defaults = {
        "interval_seconds": "60", "lifecycle": "'active'", "status": "'unknown'",
        "url_version": "1", "config_generation": "1", "consecutive_successes": "0",
        "consecutive_failures": "0", "created_at": "now()", "updated_at": "now()",
    }
    assert {col.name: str(col.server_default.arg) for col in monitor.c
            if col.server_default is not None and col.identity is None} == defaults
    assert monitor.c.updated_at.onupdate is not None
    for model, nullable in (
        (Monitor, "last_valid_check_at next_check_at"),
        (CheckResult, "started_at http_status response_time_ms elapsed_ms failure_reason exclusion_reason"),
        (Incident, "closed_at closure_reason"),
    ):
        assert {col.name for col in model.__table__.c if col.nullable} == set(nullable.split())


def test_history_uses_restrict_and_explicit_loading() -> None:
    configure_mappers()
    for model in (CheckResult, Incident, MonitorURLVersion):
        (foreign_key,) = (key for key in model.__table__.foreign_keys if key.target_fullname == "monitors.id")
        assert foreign_key.target_fullname == "monitors.id" and foreign_key.ondelete == "RESTRICT"
        assert model.monitor.property.lazy == "raise"
    for relation in (Monitor.check_results, Monitor.incidents, Monitor.url_versions):
        assert relation.property.lazy == "raise" and relation.property.passive_deletes == "all"
        assert not relation.property.cascade.delete and not relation.property.cascade.delete_orphan


def test_indexes_and_idempotency_key() -> None:
    (due,) = Monitor.__table__.indexes
    assert due.name == "ix_monitors_next_check_at_id"
    assert str(due.dialect_options["postgresql"]["where"]) == "lifecycle = 'active' AND next_check_at IS NOT NULL"
    assert {index.name for index in CheckResult.__table__.indexes} == {
        "ix_check_results_completed_at_id", "ix_check_results_monitor_id_completed_at_id",
    }
    constraints = {cons.name: cons for cons in CheckResult.__table__.constraints}
    key = constraints["uq_check_results_monitor_id_config_generation_scheduled_at"]
    assert list(key.columns.keys()) == ["monitor_id", "config_generation", "scheduled_at"]
    incidents = {index.name: index for index in Incident.__table__.indexes}
    assert set(incidents) == {
        "ix_incidents_closed_at_id", "ix_incidents_monitor_id_opened_at_id", "uq_incidents_open_monitor",
    }
    opened = incidents["uq_incidents_open_monitor"]
    assert opened.unique and list(opened.columns.keys()) == ["monitor_id"]
    assert str(opened.dialect_options["postgresql"]["where"]) == "closed_at IS NULL"
    assert str(incidents["ix_incidents_closed_at_id"].dialect_options["postgresql"]["where"]) == "closed_at IS NOT NULL"


def test_check_result_outcome_constraint_matches_offline_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERVICEWATCH_DATABASE_URL", "postgresql://db.example.invalid/servicewatch")
    ini = Path(__file__).resolve().parents[1] / "alembic.ini"
    sql = StringIO()
    command.upgrade(Config(str(ini), output_buffer=sql), "0001:0002", sql=True)

    name = "ck_check_results_outcome_fields"
    constraint = next(constraint for constraint in CheckResult.__table__.constraints if constraint.name == name)
    assert f"CONSTRAINT {name} CHECK ({constraint.sqltext})" in sql.getvalue()
