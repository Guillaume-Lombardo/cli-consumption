"""Store nullable terminal tool outcomes and their projection provenance."""

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tool_calls", sa.Column("outcome", sa.String(16), nullable=True))
    op.add_column(
        "tool_calls", sa.Column("outcome_source", sa.String(32), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("tool_calls", "outcome_source")
    op.drop_column("tool_calls", "outcome")
