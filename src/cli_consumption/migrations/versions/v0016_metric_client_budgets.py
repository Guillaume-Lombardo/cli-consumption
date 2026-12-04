"""Partition the rolling OTLP write budget by non-secret metrics client label."""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

# The single credential accepted by revision 0015 is the ``default`` client.
LEGACY_CLIENT = "default"


def _create_client_budget() -> sa.Table:
    return op.create_table(
        "metric_write_budget",
        sa.Column("client", sa.String(32), primary_key=True),
        sa.Column("second", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("intervals", sa.Integer(), nullable=False),
        sa.Column("series", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "length(client) BETWEEN 1 AND 32", name="ck_metric_write_budget_client"
        ),
    )


def upgrade() -> None:
    # The table holds at most one rolling minute of counters. Copy it so an
    # upgrade does not grant the existing client a fresh budget.
    rows = (
        op.get_bind()
        .execute(sa.text("SELECT second, intervals, series FROM metric_write_budget"))
        .all()
    )
    op.drop_table("metric_write_budget")
    budget = _create_client_budget()
    if rows:
        op.bulk_insert(
            budget,
            [
                {
                    "client": LEGACY_CLIENT,
                    "second": second,
                    "intervals": intervals,
                    "series": series,
                }
                for second, intervals, series in rows
            ],
        )


def downgrade() -> None:
    # Revision 0015 has one shared budget, so per-client buckets are summed.
    rows = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT second, SUM(intervals), SUM(series) "
                "FROM metric_write_budget GROUP BY second"
            )
        )
        .all()
    )
    op.drop_table("metric_write_budget")
    budget = op.create_table(
        "metric_write_budget",
        sa.Column("second", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("intervals", sa.Integer(), nullable=False),
        sa.Column("series", sa.Integer(), nullable=False),
    )
    if rows:
        op.bulk_insert(
            budget,
            [
                {"second": second, "intervals": int(intervals), "series": int(series)}
                for second, intervals, series in rows
            ],
        )
