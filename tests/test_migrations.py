from io import StringIO
from pathlib import Path
import runpy
from unittest.mock import MagicMock, patch

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import CheckConstraint, Column, ForeignKey, Index, Integer, MetaData, Table, UniqueConstraint
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase

from backend.app.models import Base


ROOT = Path(__file__).resolve().parents[1]
DEMO_URL = "postgresql://fixture-user:fixture%40secret@db.example.invalid/servicewatch"


@pytest.fixture
def migration_config() -> Config:
    return Config(str(ROOT / "alembic.ini"), output_buffer=StringIO(), stdout=StringIO())


def test_orm_base_shares_metadata_without_creating_an_engine() -> None:
    assert issubclass(Base, DeclarativeBase)
    assert Base.metadata is Base.registry.metadata
    assert set(Base.metadata.tables) == {"monitors", "check_results", "incidents", "monitor_url_versions", "destination_approvals"}
    with patch("sqlalchemy.ext.asyncio.create_async_engine") as build:
        runpy.run_path(str(ROOT / "backend/app/models.py"))
    build.assert_not_called()


def test_constraint_naming_conventions() -> None:
    # Use scratch metadata to avoid registering test tables in the application metadata.
    metadata = MetaData(naming_convention=Base.metadata.naming_convention)
    parent = Table("parent", metadata, Column("id", Integer, primary_key=True))
    child = Table(
        "child", metadata,
        Column("id", Integer, primary_key=True),
        Column("parent_id", Integer, ForeignKey("parent.id")),
        Column("position", Integer),
        UniqueConstraint("parent_id", "position"),
        CheckConstraint("position >= 0", name="position_nonnegative"),
        Index(None, "parent_id", "position"),
    )

    assert parent.primary_key.name == "pk_parent"
    assert {constraint.name for constraint in child.constraints} == {
        "pk_child", "fk_child_parent_id_parent", "uq_child_parent_id_position",
        "ck_child_position_nonnegative",
    }
    assert {index.name for index in child.indexes} == {"ix_child_parent_id_position"}


def test_migration_config_and_baseline(migration_config: Config) -> None:
    directory = ScriptDirectory.from_config(migration_config)
    assert migration_config.get_main_option("sqlalchemy.url") is None
    assert Path(directory.dir).resolve() == ROOT / "migrations"
    assert Path(directory.dir, "script.py.mako").is_file()
    assert directory.get_heads() == ["0005"]
    assert directory.get_revision("0005").down_revision == "0004"
    assert directory.get_revision("0004").down_revision == "0003"
    head = directory.get_revision("0003")
    assert head is not None and head.down_revision == "0002"
    core = directory.get_revision("0002")
    assert core is not None and core.down_revision == "0001"
    revision = directory.get_revision("0001")
    assert revision is not None and revision.down_revision is None
    assert revision.module.upgrade() is None
    assert revision.module.downgrade() is None


@pytest.mark.parametrize("scheme", ["postgresql", "postgresql+psycopg"])
def test_offline_uses_common_metadata_and_never_builds_engine(
    migration_config: Config, monkeypatch: pytest.MonkeyPatch, scheme: str,
) -> None:
    url = DEMO_URL.replace("postgresql://", f"{scheme}://", 1)
    monkeypatch.setenv("SERVICEWATCH_DATABASE_URL", url)
    with (
        patch.object(EnvironmentContext, "configure", autospec=True, side_effect=EnvironmentContext.configure) as configure,
        patch("backend.app.database.create_database_engine") as build,
    ):
        command.upgrade(migration_config, "0001", sql=True)
        baseline_sql = migration_config.output_buffer.getvalue()
        command.upgrade(migration_config, "0001:head", sql=True)
        command.downgrade(migration_config, "0005:base", sql=True)
    build.assert_not_called()
    assert configure.call_count == 3
    for call in configure.call_args_list:
        assert call.kwargs["target_metadata"] is Base.metadata
        assert call.kwargs["dialect_name"] == "postgresql+psycopg"
        assert "url" not in call.kwargs
    sql = migration_config.output_buffer.getvalue()
    assert "INSERT INTO alembic_version" in baseline_sql
    assert baseline_sql.count("CREATE TABLE") == 1
    assert "CREATE TABLE alembic_version" in baseline_sql and "'0001'" in baseline_sql
    assert "CREATE TABLE destination_approvals" in sql and "DROP TABLE destination_approvals" in sql
    assert "CHECK (octet_length(url) <= 2048)" in sql
    assert "DROP CONSTRAINT ck_monitor_url_versions_url_length" in sql
    assert all(value not in sql for value in (url, "fixture-user", "fixture@secret", "fixture%40secret"))


def test_offline_downgrade_tracks_only_the_revision(
    migration_config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVICEWATCH_DATABASE_URL", DEMO_URL)
    command.downgrade(migration_config, "0001:base", sql=True)
    sql = migration_config.output_buffer.getvalue()
    assert "DELETE FROM alembic_version" in sql
    assert "'0001'" in sql
    assert all(line.startswith("DROP TABLE alembic_version") for line in sql.splitlines() if line.startswith("DROP TABLE"))


@pytest.mark.parametrize("offline", [False, True], ids=["online", "offline"])
@pytest.mark.parametrize(
    ("url", "message"),
    [
        (None, "Set SERVICEWATCH_DATABASE_URL"),
        (DEMO_URL.replace("postgresql", "mysql", 1), "Invalid ServiceWatch settings"),
        (DEMO_URL.replace("postgresql", "postgresql+asyncpg", 1), "Invalid or unsupported"),
        (DEMO_URL + "?plugin=fixture-plugin", "Invalid or unsupported"),
    ],
)
def test_invalid_config_is_safe(
    migration_config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    url: str | None, message: str, offline: bool,
) -> None:
    if url is not None:
        monkeypatch.setenv("SERVICEWATCH_DATABASE_URL", url)
    with pytest.raises(CommandError, match=message) as caught:
        command.upgrade(migration_config, "head", sql=offline)
    captured = capsys.readouterr()
    assert caught.value.__context__ is None
    assert all(secret not in str(caught.value) + captured.out + captured.err for secret in (
        "fixture-user", "fixture%40secret", "fixture@secret",
    ))


def test_online_closes_connection_and_disposes_on_migration_error(
    migration_config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVICEWATCH_DATABASE_URL", DEMO_URL)
    from sqlalchemy.ext.asyncio import AsyncEngine

    engine = MagicMock(spec=AsyncEngine)
    connection_context = engine.connect.return_value
    connection = connection_context.__aenter__.return_value
    connection.run_sync.side_effect = OperationalError(None, None, RuntimeError(DEMO_URL))
    with patch("backend.app.database.create_database_engine", return_value=engine):
        with pytest.raises(CommandError, match="Database migration failed") as caught:
            command.upgrade(migration_config, "head")
    connection_context.__aexit__.assert_awaited_once()
    engine.dispose.assert_awaited_once()
    assert caught.value.__context__ is None and DEMO_URL not in str(caught.value)
