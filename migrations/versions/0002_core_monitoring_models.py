"""Create monitoring targets, check results, and incidents."""

from alembic import op
import sqlalchemy as sa


revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('monitors',
        sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column('name', sa.Text(), nullable=False),
        sa.Column('url', sa.Text(), nullable=False),
        sa.Column('interval_seconds', sa.Integer(), server_default=sa.text('60'), nullable=False),
        sa.Column('lifecycle', sa.Text(), server_default=sa.text("'active'"), nullable=False),
        sa.Column('status', sa.Text(), server_default=sa.text("'unknown'"), nullable=False),
        sa.Column('url_version', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('config_generation', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('consecutive_successes', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('consecutive_failures', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('last_valid_check_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('next_check_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("btrim(name) <> ''", name=op.f('ck_monitors_name_not_blank')),
        sa.CheckConstraint("btrim(url) <> ''", name=op.f('ck_monitors_url_not_blank')),
        sa.CheckConstraint("lifecycle IN ('active', 'paused', 'archived')", name=op.f('ck_monitors_lifecycle')),
        sa.CheckConstraint("status IN ('unknown', 'up', 'down')", name=op.f('ck_monitors_status')),
        sa.CheckConstraint('consecutive_successes >= 0 AND consecutive_failures >= 0 AND (consecutive_successes = 0 OR consecutive_failures = 0)', name=op.f('ck_monitors_valid_streaks')),
        sa.CheckConstraint('interval_seconds >= 30', name=op.f('ck_monitors_min_interval')),
        sa.CheckConstraint('url_version > 0 AND config_generation > 0', name=op.f('ck_monitors_positive_versions')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_monitors'))
    )
    op.create_index(op.f('ix_monitors_next_check_at_id'), 'monitors', ['next_check_at', 'id'], unique=False, postgresql_where=sa.text("lifecycle = 'active' AND next_check_at IS NOT NULL"))
    op.create_table('check_results',
        sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column('monitor_id', sa.BigInteger(), nullable=False),
        sa.Column('url_version', sa.Integer(), nullable=False),
        sa.Column('url_snapshot', sa.Text(), nullable=False),
        sa.Column('config_generation', sa.Integer(), nullable=False),
        sa.Column('scheduled_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('result', sa.Text(), nullable=False),
        sa.Column('http_status', sa.SmallInteger(), nullable=True),
        sa.Column('response_time_ms', sa.Integer(), nullable=True),
        sa.Column('elapsed_ms', sa.Integer(), nullable=True),
        sa.Column('failure_reason', sa.Text(), nullable=True),
        sa.Column('exclusion_reason', sa.Text(), nullable=True),
        sa.CheckConstraint(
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
            name=op.f('ck_check_results_outcome_fields'),
        ),
        sa.CheckConstraint("btrim(url_snapshot) <> ''", name=op.f('ck_check_results_url_snapshot_not_blank')),
        sa.CheckConstraint("exclusion_reason IN ('monitor_paused', 'monitor_archived', 'url_changed', 'config_changed')", name=op.f('ck_check_results_exclusion_reason')),
        sa.CheckConstraint("failure_reason IN ('http_status', 'dns_error', 'connection_error', 'tls_error', 'timeout', 'header_limit')", name=op.f('ck_check_results_failure_reason')),
        sa.CheckConstraint("result IN ('success', 'failure', 'blocked', 'missed')", name=op.f('ck_check_results_result')),
        sa.CheckConstraint('elapsed_ms >= 0', name=op.f('ck_check_results_nonnegative_elapsed')),
        sa.CheckConstraint('http_status BETWEEN 100 AND 599', name=op.f('ck_check_results_http_status_range')),
        sa.CheckConstraint('response_time_ms >= 0', name=op.f('ck_check_results_nonnegative_response_time')),
        sa.CheckConstraint('response_time_ms IS NULL OR (elapsed_ms IS NOT NULL AND response_time_ms <= elapsed_ms)', name=op.f('ck_check_results_response_within_elapsed')),
        sa.CheckConstraint('started_at IS NULL OR completed_at >= started_at', name=op.f('ck_check_results_completed_after_start')),
        sa.CheckConstraint('url_version > 0 AND config_generation > 0', name=op.f('ck_check_results_positive_versions')),
        sa.ForeignKeyConstraint(['monitor_id'], ['monitors.id'], name=op.f('fk_check_results_monitor_id_monitors'), ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_check_results')),
        sa.UniqueConstraint('monitor_id', 'config_generation', 'scheduled_at', name=op.f('uq_check_results_monitor_id_config_generation_scheduled_at'))
    )
    op.create_index(op.f('ix_check_results_completed_at_id'), 'check_results', ['completed_at', 'id'], unique=False)
    op.create_index(op.f('ix_check_results_monitor_id_completed_at_id'), 'check_results', ['monitor_id', 'completed_at', 'id'], unique=False)
    op.create_table('incidents',
        sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column('monitor_id', sa.BigInteger(), nullable=False),
        sa.Column('url_version', sa.Integer(), nullable=False),
        sa.Column('url_snapshot', sa.Text(), nullable=False),
        sa.Column('opened_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('cause', sa.Text(), nullable=False),
        sa.Column('closure_reason', sa.Text(), nullable=True),
        sa.CheckConstraint("(closed_at IS NULL AND closure_reason IS NULL) OR (closed_at IS NOT NULL AND closure_reason IS NOT NULL AND closure_reason IN ('recovered', 'monitor_archived', 'url_changed'))", name=op.f('ck_incidents_closure_fields')),
        sa.CheckConstraint("btrim(url_snapshot) <> ''", name=op.f('ck_incidents_url_snapshot_not_blank')),
        sa.CheckConstraint("cause IN ('http_status', 'dns_error', 'connection_error', 'tls_error', 'timeout', 'header_limit')", name=op.f('ck_incidents_cause')),
        sa.CheckConstraint('closed_at IS NULL OR closed_at >= opened_at', name=op.f('ck_incidents_closed_after_open')),
        sa.CheckConstraint('url_version > 0', name=op.f('ck_incidents_positive_url_version')),
        sa.ForeignKeyConstraint(['monitor_id'], ['monitors.id'], name=op.f('fk_incidents_monitor_id_monitors'), ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_incidents'))
    )
    op.create_index(op.f('ix_incidents_closed_at_id'), 'incidents', ['closed_at', 'id'], unique=False, postgresql_where=sa.text('closed_at IS NOT NULL'))
    op.create_index(op.f('ix_incidents_monitor_id_opened_at_id'), 'incidents', ['monitor_id', 'opened_at', 'id'], unique=False)
    op.create_index('uq_incidents_open_monitor', 'incidents', ['monitor_id'], unique=True, postgresql_where=sa.text('closed_at IS NULL'))


def downgrade() -> None:
    # Dropping each table also removes its constraints and indexes.
    op.drop_table("incidents")
    op.drop_table("check_results")
    op.drop_table("monitors")
