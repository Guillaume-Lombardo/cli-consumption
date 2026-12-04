"""Store local statusline quota observations.

Revision ID: 0014
Revises: 0013
"""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "statusline_quota_observations",
        sa.Column("minute", sa.String(64), primary_key=True),
        sa.Column("window", sa.String(16), primary_key=True),
        sa.Column("observed_at", sa.String(64), nullable=False),
        sa.Column("used_percent", sa.Float(), nullable=False),
        sa.Column("resets_at", sa.String(64), nullable=False),
        sa.CheckConstraint(
            "\"window\" IN ('5h', '7d', 'spend')", name="ck_statusline_quota_window"
        ),
        sa.CheckConstraint(
            "used_percent BETWEEN 0 AND CASE WHEN \"window\" = 'spend' "
            "THEN 10000 ELSE 100 END",
            name="ck_statusline_quota_percent",
        ),
        sa.CheckConstraint(
            "minute <= observed_at AND observed_at < resets_at",
            name="ck_statusline_quota_time",
        ),
    )
    op.create_index(
        "ix_statusline_quota_observations_observed_at",
        "statusline_quota_observations",
        ["observed_at"],
    )
    op.create_index(
        "ix_statusline_quota_window_observed_at",
        "statusline_quota_observations",
        ["window", "observed_at"],
    )


def downgrade() -> None:
    # Local-only samples cannot be recovered from a snapshot or replay.
    op.drop_table("statusline_quota_observations")
