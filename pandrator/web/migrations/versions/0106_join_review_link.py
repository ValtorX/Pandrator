"""Join the fork with upstream review link storage."""

revision = "0106_join_review_link"
down_revision = ("0105_join_shared_cues", "0105_review_link_material")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Both parents supply the schema changes."""


def downgrade() -> None:
    """Each parent handles its own downgrade."""
