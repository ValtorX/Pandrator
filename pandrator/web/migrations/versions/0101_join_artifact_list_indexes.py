"""Join the fork's 0100 with upstream's artifact list indexes.

Both lines descend from 0097_translation_branch_holds. A database from
either line needs the other parent's migrations before reaching this head.
"""

revision = "0101_join_artifact_list_indexes"
down_revision = ("0100_join_translation_branch_holds", "0098_artifact_list_indexes")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Both parents supply the schema changes."""


def downgrade() -> None:
    """Each parent handles its own downgrade."""
