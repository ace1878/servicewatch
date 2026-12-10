"""Record the initial revision of the empty ServiceWatch schema."""

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Establish the revision without creating application tables."""
    pass


def downgrade() -> None:
    """Remove the revision without dropping application tables."""
    pass
