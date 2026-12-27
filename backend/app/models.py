from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    MetaData,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    """Common base and metadata for ServiceWatch ORM models."""

    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
        }
    )


MAX_URL_BYTES = 2048
_FAILURE_REASONS = "('http_status', 'dns_error', 'connection_error', 'tls_error', 'timeout', 'header_limit')"


class Monitor(Base):
    __tablename__ = "monitors"
    __table_args__ = (
        ForeignKeyConstraint(
            ["id", "url_version", "url"],
            ["monitor_url_versions.monitor_id", "monitor_url_versions.version", "monitor_url_versions.url"],
            name="fk_monitors_current_url", ondelete="NO ACTION",
            deferrable=True, initially="DEFERRED", use_alter=True,
        ),
        CheckConstraint("btrim(name) <> ''", name="name_not_blank"),
        CheckConstraint("btrim(url) <> ''", name="url_not_blank"),
        CheckConstraint("interval_seconds >= 30", name="min_interval"),
        CheckConstraint("lifecycle IN ('active', 'paused', 'archived')", name="lifecycle"),
        CheckConstraint("status IN ('unknown', 'up', 'down')", name="status"),
        CheckConstraint("url_version > 0 AND config_generation > 0", name="positive_versions"),
        CheckConstraint(
            "consecutive_successes >= 0 AND consecutive_failures >= 0 "
            "AND (consecutive_successes = 0 OR consecutive_failures = 0)",
            name="valid_streaks",
        ),
        Index(
            None, "next_check_at", "id",
            postgresql_where=text("lifecycle = 'active' AND next_check_at IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    interval_seconds: Mapped[int] = mapped_column(Integer, server_default=text("60"))
    lifecycle: Mapped[str] = mapped_column(Text, server_default=text("'active'"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'unknown'"))
    url_version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    config_generation: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    consecutive_successes: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    consecutive_failures: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    last_valid_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )

    url_versions: Mapped[list["MonitorURLVersion"]] = relationship(
        back_populates="monitor", foreign_keys="MonitorURLVersion.monitor_id",
        lazy="raise", passive_deletes="all",
    )
    check_results: Mapped[list["CheckResult"]] = relationship(
        back_populates="monitor", lazy="raise", passive_deletes="all",
    )
    incidents: Mapped[list["Incident"]] = relationship(
        back_populates="monitor", lazy="raise", passive_deletes="all",
    )


class MonitorURLVersion(Base):
    __tablename__ = "monitor_url_versions"
    __table_args__ = (
        CheckConstraint("version > 0", name="positive_version"),
        CheckConstraint("btrim(url) <> ''", name="url_not_blank"),
        CheckConstraint(f"octet_length(url) <= {MAX_URL_BYTES}", name="url_length"),
        UniqueConstraint("monitor_id", "version", "url"),
    )

    monitor_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("monitors.id", ondelete="RESTRICT"), primary_key=True,
    )
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    monitor: Mapped[Monitor] = relationship(
        back_populates="url_versions", foreign_keys=[monitor_id], lazy="raise",
    )


class DestinationApproval(Base):
    __tablename__ = "destination_approvals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["monitor_id", "url_version", "url_snapshot"],
            ["monitor_url_versions.monitor_id", "monitor_url_versions.version", "monitor_url_versions.url"],
            name="fk_approval_url", ondelete="RESTRICT",
        ),
        CheckConstraint("monitor_id > 0 AND url_version > 0", name="positive_identity"),
        CheckConstraint("revoked_at IS NULL OR revoked_at >= approved_at", name="time_order"),
    )

    monitor_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    url_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    url_snapshot: Mapped[str] = mapped_column(Text)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CheckResult(Base):
    __tablename__ = "check_results"
    __table_args__ = (
        ForeignKeyConstraint(
            ["monitor_id", "url_version", "url_snapshot"],
            ["monitor_url_versions.monitor_id", "monitor_url_versions.version", "monitor_url_versions.url"],
            name="fk_check_results_url", ondelete="RESTRICT",
        ),
        UniqueConstraint("monitor_id", "config_generation", "scheduled_at"),
        CheckConstraint("url_version > 0 AND config_generation > 0", name="positive_versions"),
        CheckConstraint("btrim(url_snapshot) <> ''", name="url_snapshot_not_blank"),
        CheckConstraint("result IN ('success', 'failure', 'blocked', 'missed')", name="result"),
        CheckConstraint("http_status BETWEEN 100 AND 599", name="http_status_range"),
        CheckConstraint("response_time_ms >= 0", name="nonnegative_response_time"),
        CheckConstraint("elapsed_ms >= 0", name="nonnegative_elapsed"),
        CheckConstraint(
            "response_time_ms IS NULL OR (elapsed_ms IS NOT NULL AND response_time_ms <= elapsed_ms)",
            name="response_within_elapsed",
        ),
        CheckConstraint("started_at IS NULL OR completed_at >= started_at", name="completed_after_start"),
        CheckConstraint(f"failure_reason IN {_FAILURE_REASONS}", name="failure_reason"),
        CheckConstraint(
            "exclusion_reason IN ('monitor_paused', 'monitor_archived', 'url_changed', 'config_changed')",
            name="exclusion_reason",
        ),
        CheckConstraint(
            "(result = 'success' AND failure_reason IS NULL AND started_at IS NOT NULL "
            "AND http_status IS NOT NULL AND http_status BETWEEN 200 AND 299 "
            "AND response_time_ms IS NOT NULL AND elapsed_ms IS NOT NULL) "
            "OR (result = 'failure' AND failure_reason IS NOT NULL AND started_at IS NOT NULL "
            "AND elapsed_ms IS NOT NULL AND ("
            "(failure_reason = 'http_status' AND http_status IS NOT NULL "
            "AND http_status NOT BETWEEN 200 AND 299 AND response_time_ms IS NOT NULL) "
            "OR (failure_reason IN ('dns_error', 'connection_error', 'tls_error') "
            "AND http_status IS NULL AND response_time_ms IS NULL) "
            "OR (failure_reason IN ('timeout', 'header_limit') AND response_time_ms IS NULL))) "
            "OR (result IN ('blocked', 'missed') AND failure_reason IS NULL "
            "AND http_status IS NULL AND response_time_ms IS NULL)",
            name="outcome_fields",
        ),
        Index(None, "monitor_id", "completed_at", "id"),
        Index(None, "completed_at", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    monitor_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("monitors.id", ondelete="RESTRICT"))
    url_version: Mapped[int] = mapped_column(Integer)
    url_snapshot: Mapped[str] = mapped_column(Text)
    config_generation: Mapped[int] = mapped_column(Integer)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    result: Mapped[str] = mapped_column(Text)
    http_status: Mapped[int | None] = mapped_column(SmallInteger)
    response_time_ms: Mapped[int | None] = mapped_column(Integer)
    elapsed_ms: Mapped[int | None] = mapped_column(Integer)
    failure_reason: Mapped[str | None] = mapped_column(Text)
    exclusion_reason: Mapped[str | None] = mapped_column(Text)

    monitor: Mapped[Monitor] = relationship(back_populates="check_results", lazy="raise")


class Incident(Base):
    __tablename__ = "incidents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["monitor_id", "url_version", "url_snapshot"],
            ["monitor_url_versions.monitor_id", "monitor_url_versions.version", "monitor_url_versions.url"],
            name="fk_incidents_url", ondelete="RESTRICT",
        ),
        CheckConstraint("url_version > 0", name="positive_url_version"),
        CheckConstraint("btrim(url_snapshot) <> ''", name="url_snapshot_not_blank"),
        CheckConstraint(f"cause IN {_FAILURE_REASONS}", name="cause"),
        CheckConstraint("closed_at IS NULL OR closed_at >= opened_at", name="closed_after_open"),
        CheckConstraint(
            "(closed_at IS NULL AND closure_reason IS NULL) OR "
            "(closed_at IS NOT NULL AND closure_reason IS NOT NULL "
            "AND closure_reason IN ('recovered', 'monitor_archived', 'url_changed'))",
            name="closure_fields",
        ),
        Index(None, "monitor_id", "opened_at", "id"),
        Index(None, "closed_at", "id", postgresql_where=text("closed_at IS NOT NULL")),
        Index("uq_incidents_open_monitor", "monitor_id", unique=True, postgresql_where=text("closed_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    monitor_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("monitors.id", ondelete="RESTRICT"))
    url_version: Mapped[int] = mapped_column(Integer)
    url_snapshot: Mapped[str] = mapped_column(Text)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cause: Mapped[str] = mapped_column(Text)
    closure_reason: Mapped[str | None] = mapped_column(Text)

    monitor: Mapped[Monitor] = relationship(back_populates="incidents", lazy="raise")
