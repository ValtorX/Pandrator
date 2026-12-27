"""Join the fork's 0102 with upstream's quick job flag.

Both lines descend from 0099_speech_plan_status_indexes. A database from
either line needs the other parent's migrations before reaching this head.
"""

revision = "0103_join_job_quick"
down_revision = ("0102_join_speech_plan_status_indexes", "0100_job_quick")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Both parents supply the schema changes."""


def downgrade() -> None:
    """Each parent handles its own downgrade."""
