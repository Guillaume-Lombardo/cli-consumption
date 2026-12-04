"""Aggregate reported tool outcomes without exposing call records."""

from typing import Any, get_args

from sqlalchemy import case, func, select
from sqlalchemy.engine import Connection

from cli_consumption.adapters.registry import ADAPTER_SPECS
from cli_consumption.models import ToolOutcomeSource
from cli_consumption.reporting import (
    ExportWindow,
    ReportFilters,
    _timestamp_conditions,
    report_statement,
)
from cli_consumption.storage import ToolCall

TOOL_OUTCOME_LABEL = (
    "Reported terminal tool failures (technical only, "
    "unrelated to quality or productivity)"
)
_OUTCOME_SOURCES = get_args(ToolOutcomeSource)
_QUALIFIED_PROVIDERS = tuple(
    spec.name for spec in ADAPTER_SPECS if "toolOutcomes" in spec.usage_signals
)


def tool_outcome_report(
    connection: Connection, window: ExportWindow, filters: ReportFilters
) -> dict[str, Any]:
    selected = (
        report_statement(
            connection, "conversations", window, filters=filters, deduplicate=False
        )
        .order_by(None)
        .subquery()
    )
    calls = ToolCall.__table__
    qualified = selected.c.provider.in_(_QUALIFIED_PROVIDERS)
    source = case(
        (~qualified, "unsupported"),
        (calls.c.outcome_source.in_(_OUTCOME_SOURCES), calls.c.outcome_source),
        else_="unknown",
    )
    terminal = qualified & calls.c.outcome_source.in_(
        tuple(value for value in _OUTCOME_SOURCES if value != "sqlite-v1")
    )
    statement = (
        select(
            source.label("source"),
            func.count().label("calls"),
            func.count(case((terminal & (calls.c.outcome == "completed"), 1))).label(
                "completed"
            ),
            func.count(case((terminal & (calls.c.outcome == "failed"), 1))).label(
                "failed"
            ),
        )
        .select_from(calls.join(selected, selected.c.id == calls.c.conversation_id))
        .group_by(source)
        .order_by(source)
    )
    if window.bounded:
        statement = statement.where(*_timestamp_conditions(calls.c.timestamp, window))
    coverage = []
    completed = failed = unknown = 0
    for row in connection.execute(statement):
        unknown_calls = row.calls - row.completed - row.failed
        coverage.append(
            {
                "source": row.source,
                "completed": row.completed,
                "failed": row.failed,
                "unknown": unknown_calls,
            }
        )
        completed += row.completed
        failed += row.failed
        unknown += unknown_calls
    known = completed + failed
    label = TOOL_OUTCOME_LABEL
    if known and unknown:
        label = f"{label} — measured subset"
    return {
        "label": label,
        "completed": completed,
        "failed": failed,
        "unknown": unknown,
        "known": known,
        "rate": round(failed / known, 6) if known else None,
        "coverage": coverage,
    }
