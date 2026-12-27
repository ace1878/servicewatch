"""Start with no destination approvals, including for existing monitors."""

import sqlalchemy as sa
from alembic import op


revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "destination_approvals",
        sa.Column("monitor_id", sa.BigInteger(), primary_key=True),
        sa.Column("url_version", sa.Integer(), primary_key=True),
        sa.Column("url_snapshot", sa.Text(), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["monitor_id", "url_version", "url_snapshot"],
            ["monitor_url_versions.monitor_id", "monitor_url_versions.version", "monitor_url_versions.url"],
            name="fk_approval_url", ondelete="RESTRICT",
        ),
        sa.CheckConstraint("monitor_id > 0 AND url_version > 0", name="positive_identity"),
        sa.CheckConstraint("revoked_at IS NULL OR revoked_at >= approved_at", name="time_order"),
    )


def downgrade() -> None:
    op.drop_table("destination_approvals")
