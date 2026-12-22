"""Join the fork's 0101 with upstream's speech plan status indexes.

Both lines descend from 0098_artifact_list_indexes. A database from
either line needs the other parent's migrations before reaching this head.
"""

revision = "0102_join_speech_plan_status_indexes"
down_revision = ("0101_join_artifact_list_indexes", "0099_speech_plan_status_indexes")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Both parents supply the schema changes."""


def downgrade() -> None:
    """Each parent handles its own downgrade."""
