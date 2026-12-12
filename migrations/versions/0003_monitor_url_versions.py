"""Backfill immutable per-monitor URL versions and validate snapshots."""

from alembic import op
import sqlalchemy as sa


revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


# UNION deduplicates identical triples only. Keep gaps in historical versions.
_CANDIDATES = """
    SELECT id AS monitor_id, url_version AS version, url FROM monitors
    UNION
    SELECT monitor_id, url_version, url_snapshot FROM check_results
    UNION
    SELECT monitor_id, url_version, url_snapshot FROM incidents
"""


def upgrade() -> None:
    # Hold off writes until validation, backfill and FK installation all commit.
    op.execute("LOCK TABLE monitors, check_results, incidents IN SHARE ROW EXCLUSIVE MODE")
    op.create_table(
        "monitor_url_versions",
        sa.Column("monitor_id", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("monitor_id", "version", name=op.f("pk_monitor_url_versions")),
        sa.UniqueConstraint("monitor_id", "version", "url", name=op.f("uq_monitor_url_versions_monitor_id_version_url")),
        sa.ForeignKeyConstraint(
            ["monitor_id"], ["monitors.id"], ondelete="RESTRICT",
            name=op.f("fk_monitor_url_versions_monitor_id_monitors"),
        ),
        sa.CheckConstraint("version > 0", name=op.f("ck_monitor_url_versions_positive_version")),
        sa.CheckConstraint("btrim(url) <> ''", name=op.f("ck_monitor_url_versions_url_not_blank")),
    )
    op.execute(f"""
        DO $validate$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM ({_CANDIDATES}) AS candidate
                JOIN monitors AS m ON m.id = candidate.monitor_id
                GROUP BY candidate.monitor_id, candidate.version, m.url_version
                HAVING count(*) > 1 OR candidate.version > m.url_version
            ) THEN
                RAISE EXCEPTION 'Conflicting or future URL version in legacy data';
            END IF;
        END
        $validate$
    """)
    op.execute(f"INSERT INTO monitor_url_versions (monitor_id, version, url) {_CANDIDATES}")

    target = ["monitor_id", "version", "url"]
    op.create_foreign_key(
        "fk_monitors_current_url", "monitors", "monitor_url_versions",
        ["id", "url_version", "url"], target, ondelete="NO ACTION",
        deferrable=True, initially="DEFERRED",
    )
    for table in ("check_results", "incidents"):
        op.create_foreign_key(
            f"fk_{table}_url", table, "monitor_url_versions",
            ["monitor_id", "url_version", "url_snapshot"], target, ondelete="RESTRICT",
        )

    op.execute("""
        CREATE FUNCTION reject_url_version_change() RETURNS trigger
        LANGUAGE plpgsql AS $protect$
        BEGIN
            RAISE EXCEPTION 'URL versions are append-only'
                USING ERRCODE = '23514', CONSTRAINT = 'url_versions_append_only';
        END
        $protect$
    """)
    op.execute("""
        CREATE TRIGGER url_versions_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON monitor_url_versions
        FOR EACH STATEMENT EXECUTE FUNCTION reject_url_version_change()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER url_versions_append_only ON monitor_url_versions")
    op.execute("DROP FUNCTION reject_url_version_change()")
    for table in ("incidents", "check_results"):
        op.drop_constraint(f"fk_{table}_url", table, type_="foreignkey")
    op.drop_constraint("fk_monitors_current_url", "monitors", type_="foreignkey")
    op.drop_table("monitor_url_versions")
