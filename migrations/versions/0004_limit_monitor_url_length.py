"""Bound URL storage without rewriting version history."""

from alembic import op


revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

_NAME = "ck_monitor_url_versions_url_length"


def upgrade() -> None:
    # Exclude writers until the new CHECK is installed in this transaction.
    op.execute("LOCK TABLE monitor_url_versions IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        DO $validate$
        BEGIN
            IF EXISTS (SELECT 1 FROM monitor_url_versions WHERE octet_length(url) > 2048) THEN
                RAISE EXCEPTION 'Existing URL version exceeds 2048 bytes';
            END IF;
        END
        $validate$
    """)
    op.create_check_constraint(op.f(_NAME), "monitor_url_versions", "octet_length(url) <= 2048")


def downgrade() -> None:
    op.drop_constraint(op.f(_NAME), "monitor_url_versions", type_="check")
