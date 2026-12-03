"""Record the replicated-call key of each model call (ADR 0010).

Revision ID: 0009
Revises: 0008
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing rows keep null and are always counted until an identical copy of
    # their conversation is collected again and fills the key.
    with op.batch_alter_table("model_calls") as batch:
        batch.add_column(sa.Column("dedup_key", sa.String(length=64), nullable=True))
        batch.create_index("ix_model_calls_dedup_key", ["dedup_key"], unique=False)


def downgrade() -> None:
    # Only the key is discarded; every stored copy and its counters remain.
    with op.batch_alter_table("model_calls") as batch:
        batch.drop_index("ix_model_calls_dedup_key")
        batch.drop_column("dedup_key")
