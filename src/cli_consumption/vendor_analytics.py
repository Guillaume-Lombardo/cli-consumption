"""Persistence and private operator reporting for Anthropic vendor data."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine

from cli_consumption.storage import VendorClaudeCodeDaily, VendorClaudeCodeOrganization

if TYPE_CHECKING:
    from cli_consumption.adapters.claude_code_analytics import DailyAnalytics


class VendorAnalyticsError(RuntimeError):
    """Fixed diagnostic for a vendor report rejected by the database boundary."""


def save_claude_code_day(engine: Engine, day: date, report: DailyAnalytics) -> None:
    insert = pg_insert if engine.dialect.name == "postgresql" else sqlite_insert
    statement = insert(VendorClaudeCodeDaily).values(
        day=day, totals=report.totals, identities=report.identities
    )
    with engine.begin() as connection:
        if report.organization_fingerprint is None:
            # An empty report cannot attest its organization. It can mark a
            # missing day as empty, but cannot erase a previously verified day.
            connection.execute(
                statement.on_conflict_do_nothing(
                    index_elements=[VendorClaudeCodeDaily.day]
                )
            )
            previous = connection.scalar(
                select(VendorClaudeCodeDaily.totals).where(
                    VendorClaudeCodeDaily.day == day
                )
            )
            if previous and previous.get("core"):
                raise VendorAnalyticsError("analytics_unverified_empty_report")
            return

        binding = insert(VendorClaudeCodeOrganization).values(
            id=1, fingerprint=report.organization_fingerprint
        )
        connection.execute(
            binding.on_conflict_do_nothing(
                index_elements=[VendorClaudeCodeOrganization.id]
            )
        )
        if report.organization_fingerprint != connection.scalar(
            select(VendorClaudeCodeOrganization.fingerprint)
        ):
            raise VendorAnalyticsError("analytics_organization_mismatch")
        connection.execute(
            statement.on_conflict_do_update(
                index_elements=[VendorClaudeCodeDaily.day],
                set_={
                    "totals": statement.excluded.totals,
                    "identities": statement.excluded.identities,
                },
            )
        )


def read_claude_code_day(
    engine: Engine, day: date, *, include_identity: bool = False
) -> dict[str, object]:
    query = select(VendorClaudeCodeDaily.totals).where(VendorClaudeCodeDaily.day == day)
    if include_identity:
        query = query.add_columns(VendorClaudeCodeDaily.identities)
    with engine.connect() as connection:
        row = connection.execute(query).one_or_none()
    result: dict[str, object] = {
        "source": "vendor",
        "provider": "anthropic",
        "product": "Claude Code Analytics",
        "day": day.isoformat(),
        "totals": row[0] if row is not None else None,
    }
    if include_identity and row is not None and row[1] is not None:
        result["identities"] = row[1]
    return result
