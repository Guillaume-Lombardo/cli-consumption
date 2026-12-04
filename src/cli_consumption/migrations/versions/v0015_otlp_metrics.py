"""Store bounded OTLP aggregates independently of file-derived usage."""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "metric_series",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("stream_key", sa.String(64), nullable=False),
        sa.Column("session_key", sa.String(64), nullable=True),
        sa.CheckConstraint("length(id) = 64", name="ck_metric_series_id"),
        sa.CheckConstraint(
            "session_key IS NULL OR length(session_key) = 64",
            name="ck_metric_series_session",
        ),
    )
    op.create_table(
        "metric_identities",
        sa.Column(
            "series_id",
            sa.String(64),
            sa.ForeignKey("metric_series.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("kind", sa.String(32), primary_key=True),
        sa.Column("value", sa.String(260), nullable=False),
    )
    op.create_table(
        "metric_intervals",
        sa.Column(
            "series_id",
            sa.String(64),
            sa.ForeignKey("metric_series.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("start_ns", sa.BigInteger(), primary_key=True),
        sa.Column("delta_end_ns", sa.BigInteger(), primary_key=True),
        sa.Column("end_ns", sa.BigInteger(), nullable=False),
        sa.Column("value", sa.BigInteger(), nullable=False),
        sa.Column("baseline", sa.BigInteger(), nullable=True),
        sa.CheckConstraint(
            "start_ns > 0 AND end_ns >= start_ns "
            "AND (delta_end_ns = 0 OR (delta_end_ns = end_ns AND end_ns > start_ns))",
            name="ck_metric_interval_times",
        ),
        sa.CheckConstraint(
            "baseline IS NULL OR (delta_end_ns = 0 AND baseline BETWEEN 0 AND value)",
            name="ck_metric_interval_baseline",
        ),
        sa.CheckConstraint(
            "value BETWEEN 0 AND 1000000000000", name="ck_metric_interval_value"
        ),
    )
    op.create_index("ix_metric_intervals_end_ns", "metric_intervals", ["end_ns"])
    retention = op.create_table(
        "metric_retention",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("cutoff_ns", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_metric_retention_singleton"),
    )
    op.bulk_insert(retention, [{"id": 1, "cutoff_ns": 0}])
    op.create_table(
        "metric_write_budget",
        sa.Column("second", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("intervals", sa.Integer(), nullable=False),
        sa.Column("series", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("metric_write_budget")
    op.drop_table("metric_retention")
    op.drop_index("ix_metric_intervals_end_ns", table_name="metric_intervals")
    op.drop_table("metric_intervals")
    op.drop_table("metric_identities")
    op.drop_table("metric_series")
