"""Record which normalization generation produced each stored conversation.

Revision ID: 0010
Revises: 0009
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("normalization_version", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    # Native DROP COLUMN avoids rebuilding the referenced conversations table
    # (and cascading into its children on SQLite).
    op.drop_column("conversations", "normalization_version")
