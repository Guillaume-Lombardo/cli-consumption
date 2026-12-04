"""Store content-free git commit counters.

Revision ID: 0013
Revises: 0012
"""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "git_commits",
        sa.Column("project", sa.String(512), primary_key=True),
        sa.Column("fingerprint", sa.String(32), primary_key=True),
        sa.Column("committed_at", sa.String(64), nullable=False),
        sa.Column("additions", sa.BigInteger(), nullable=False),
        sa.Column("deletions", sa.BigInteger(), nullable=False),
        sa.Column("files_changed", sa.Integer(), nullable=False),
        sa.Column("author_identity", sa.String(332), nullable=True),
        sa.CheckConstraint(
            "length(fingerprint) = 32", name="ck_git_commit_fingerprint"
        ),
        sa.CheckConstraint(
            "additions BETWEEN 0 AND 1000000000", name="ck_git_commit_additions"
        ),
        sa.CheckConstraint(
            "deletions BETWEEN 0 AND 1000000000", name="ck_git_commit_deletions"
        ),
        sa.CheckConstraint(
            "files_changed BETWEEN 0 AND 10000000", name="ck_git_commit_files"
        ),
    )
    op.create_index("ix_git_commits_committed_at", "git_commits", ["committed_at"])


def downgrade() -> None:
    # Git counters are independent of conversations and sync receipts. A later
    # upgrade restores them from the next collection or upload of the same window.
    op.drop_index("ix_git_commits_committed_at", table_name="git_commits")
    op.drop_table("git_commits")
