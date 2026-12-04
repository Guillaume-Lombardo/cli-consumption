"""Local quota storage for the standard-library statusline entry point."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic

from cli_consumption.timestamps import canonical_timestamp

QUOTA_TABLE = "statusline_quota_observations"
RETENTION = timedelta(days=90)
WINDOW_MINUTES = {"5h": 300, "7d": 10080, "spend": None}
MAX_SPEND_PERCENT = 10_000
_PURGE_BATCH = 512
_WRITE_BUDGET_SECONDS = 0.01


@dataclass(frozen=True, slots=True)
class QuotaWindow:
    label: str
    used_percent: float
    resets_at: datetime | None


def record_local_quotas(
    uri: str, windows: Sequence[QuotaWindow], observed: datetime
) -> None:
    """Attempt a small transaction after rendering, with no lock wait or retry."""
    timestamp = canonical_timestamp(observed)
    minute = canonical_timestamp(observed.replace(second=0, microsecond=0))
    cutoff = canonical_timestamp(observed - RETENTION)
    rows = [
        (
            minute,
            window.label,
            timestamp,
            window.used_percent,
            canonical_timestamp(reset),
        )
        for window in windows
        if (reset := window.resets_at) is not None
        and (
            (minutes := WINDOW_MINUTES[window.label]) is None
            or reset - observed <= timedelta(minutes=minutes)
        )
    ]
    deadline = monotonic() + _WRITE_BUDGET_SECONDS
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as connection:
            if monotonic() >= deadline:
                return
            connection.set_progress_handler(lambda: int(monotonic() >= deadline), 100)
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.executemany(
                    """
                    INSERT INTO statusline_quota_observations
                        (minute, window, observed_at, used_percent, resets_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (minute, window) DO NOTHING
                    """,
                    rows,
                )
                connection.execute(
                    """
                    DELETE FROM statusline_quota_observations
                    WHERE (minute, window) IN (
                        SELECT minute, window FROM statusline_quota_observations
                        WHERE observed_at < ?
                        ORDER BY observed_at LIMIT ?
                    )
                    """,
                    (cutoff, _PURGE_BATCH),
                )
                if monotonic() >= deadline:
                    connection.rollback()
    except (sqlite3.Error, OSError, ValueError):
        # Busy, missing, old, or unwritable databases simply miss this sample.
        return
