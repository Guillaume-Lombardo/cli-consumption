"""Store provider-reported rate limit windows.

Revision ID: 0012
Revises: 0011
"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rate_limit_samples",
        sa.Column(
            "conversation_id",
            sa.String(512),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("sequence", sa.Integer(), primary_key=True),
        sa.Column("window", sa.String(16), nullable=False),
        sa.Column("window_minutes", sa.Integer(), nullable=False),
        sa.Column("used_percent", sa.Float(), nullable=False),
        sa.Column("timestamp", sa.String(64), nullable=False),
        sa.Column("resets_at", sa.String(64), nullable=False),
        sa.Column("rate_limit_reached_type", sa.String(16), nullable=True),
        sa.Column("spend_control_reached", sa.Boolean(), nullable=True),
        sa.CheckConstraint(
            "sequence BETWEEN 1 AND 250000", name="ck_rate_limit_sample_sequence"
        ),
        sa.CheckConstraint(
            "\"window\" IN ('primary', 'secondary')", name="ck_rate_limit_sample_window"
        ),
        sa.CheckConstraint(
            "window_minutes BETWEEN 1 AND 527040", name="ck_rate_limit_sample_minutes"
        ),
        sa.CheckConstraint(
            "used_percent BETWEEN 0 AND 100", name="ck_rate_limit_sample_percent"
        ),
        sa.CheckConstraint("resets_at >= timestamp", name="ck_rate_limit_sample_time"),
        sa.CheckConstraint(
            "rate_limit_reached_type IN ('rate-limit', 'credits', 'usage-limit')",
            name="ck_rate_limit_sample_reason",
        ),
    )
    op.create_index(
        "ix_rate_limit_samples_timestamp", "rate_limit_samples", ["timestamp"]
    )


def downgrade() -> None:
    # Let the same signed file, local rollout, or idempotent upload restore its
    # observations after a later upgrade. Receipts identify runs, not conversations.
    op.execute(
        """
        DELETE FROM sync_receipts
        WHERE ingestion_run_id IN (
            SELECT id FROM ingestion_runs
            WHERE provider IN (
                SELECT conversations.provider FROM conversations
                JOIN rate_limit_samples
                    ON conversations.id = rate_limit_samples.conversation_id
            )
        )
        """
    )
    op.drop_table("rate_limit_samples")
