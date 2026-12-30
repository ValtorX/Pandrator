"""Join the fork's 0103 with upstream's shared subtitle cues.

Both lines descend from 0100_job_quick. A database from either line needs the
other parent's migrations before reaching this head.
"""

revision = "0105_join_shared_cues"
down_revision = ("0103_join_job_quick", "0104_shared_cues")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Both parents supply the schema changes."""


def downgrade() -> None:
    """Each parent handles its own downgrade."""
