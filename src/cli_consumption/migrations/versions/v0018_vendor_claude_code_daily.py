"""Store one complete day of Anthropic-reported usage separately from local usage."""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "vendor_claude_code_organization",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_vendor_claude_code_single_organization"),
    )
    op.create_table(
        "vendor_claude_code_daily",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("totals", sa.JSON(), nullable=False),
        sa.Column("identities", sa.JSON(none_as_null=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("vendor_claude_code_daily")
    op.drop_table("vendor_claude_code_organization")
