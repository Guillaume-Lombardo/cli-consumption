"""Synthetic records and the cross-check fixture for usage insight indicators."""

from __future__ import annotations

import copy
import json
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from report_fixtures import CANARY, FIXED_INGESTION_TIME, ZERO, _Builder, tokens
from sqlalchemy import update
from sqlalchemy.engine import Engine

from cli_consumption.dashboard import build_dashboard_dataset
from cli_consumption.insights_report import compute_insights
from cli_consumption.models import Snapshot
from cli_consumption.reporting import ExportWindow, ReportFilters
from cli_consumption.storage import (
    IngestionRun,
    create_database_engine,
    ingest_snapshot,
)

# Tool names are dashboard metadata, never part of insight outputs.
TOOL_CANARY = "tool-name-marker-91c2"


class InsightBuilder(_Builder):
    """Extend the report builder with the records insight indicators read."""

    def named_tool(
        self,
        provider: str,
        conversation_id: str,
        *,
        turn_id: str | None,
        timestamp: str,
        name: str,
    ) -> None:
        self.sequences[conversation_id] += 1
        sequence = self.sequences[conversation_id]
        self.snapshot(provider).tool_calls.append(
            {
                "id": f"{conversation_id}:tool-{sequence}",
                "conversation_id": conversation_id,
                "turn_id": turn_id,
                "sequence": sequence,
                "timestamp": timestamp,
                "tool_name": name,
                "outer_tool_name": name,
            }
        )

    def compaction(
        self, provider: str, conversation_id: str, *, timestamp: str | None
    ) -> None:
        self.sequences[conversation_id] += 1
        sequence = self.sequences[conversation_id]
        self.snapshot(provider).compaction_events.append(
            {
                "id": f"{conversation_id}:compaction-{sequence}",
                "conversation_id": conversation_id,
                "turn_id": None,
                "sequence": sequence,
                "timestamp": timestamp,
            }
        )

    def work_item(
        self,
        provider: str,
        conversation_id: str,
        *,
        turn_id: str | None,
        started_at_ms: int,
        status: str,
    ) -> None:
        self.sequences[conversation_id] += 1
        sequence = self.sequences[conversation_id]
        self.snapshot(provider).work_items.append(
            {
                "id": f"{conversation_id}:work-{sequence}",
                "conversation_id": conversation_id,
                "turn_id": turn_id,
                "sequence": sequence,
                "kind": "command",
                "tool_name": "exec_command",
                "started_at_ms": started_at_ms,
                "completed_at_ms": started_at_ms + 1_000,
                "duration_ms": 1_000,
                "status": status,
            }
        )

    def context(
        self,
        provider: str,
        conversation_id: str,
        *,
        timestamp: str,
        input_tokens: int,
        window: int,
    ) -> None:
        self.sequences[conversation_id] += 1
        sequence = self.sequences[conversation_id]
        self.snapshot(provider).context_samples.append(
            {
                "id": f"{conversation_id}:context-{sequence}",
                "conversation_id": conversation_id,
                "turn_id": None,
                "sequence": sequence,
                "timestamp": timestamp,
                "input_tokens": input_tokens,
                "context_window_tokens": window,
            }
        )

    def subagent(
        self,
        provider: str,
        *,
        machine: str,
        parent: str,
        child: str,
        tokens_used: int | None,
    ) -> None:
        self.snapshot(provider).subagents.append(
            {
                "id": f"{provider}:{machine}:{child}",
                "provider": provider,
                "source_machine": machine,
                "parent_thread_id": f"{CANARY}-{parent}",
                "child_thread_id": f"{CANARY}-{child}",
                "status": "completed",
                "created_at_ms": 1_786_000_000_000,
                "updated_at_ms": 1_786_000_100_000,
                "agent_role": "worker",
                "tokens_used": tokens_used,
            }
        )


def insight_snapshots() -> list[Snapshot]:
    """Return records that exercise every indicator and every unavailable case."""
    build = InsightBuilder()

    # Claude Code: cache reads, compactions, an abort, repeated tools, a subagent.
    parent = build.conversation(
        "claude",
        "claude-parent",
        project="alpha",
        machine="laptop",
        models=["claude-sonnet-4-5"],
        started_at="2026-08-03T09:00:00+00:00",
        ended_at="2026-08-12T10:00:00+00:00",
    )
    turns = [
        build.turn(
            "claude",
            parent,
            f"turn-{index}",
            started_at=f"2026-08-{3 + index:02d}T09:00:00+00:00",
            status="aborted" if index == 4 else "completed",
        )
        for index in range(1, 6)
    ]
    for index, turn in enumerate(turns, 1):
        build.call(
            "claude",
            parent,
            turn_id=turn,
            timestamp=f"2026-08-{3 + index:02d}T09:01:00+00:00",
            model="claude-sonnet-4-5",
            usage=tokens(uncached=4_000, cache_read=36_000, visible=500),
        )
    for day in ("04", "05", "11"):
        build.compaction("claude", parent, timestamp=f"2026-08-{day}T09:30:00+00:00")
    for name in ("Read", "Read", "Read", "Read", "Edit", "Bash", "Bash", "Bash"):
        build.named_tool(
            "claude",
            parent,
            turn_id=turns[0],
            timestamp="2026-08-04T09:02:00+00:00",
            name=name,
        )
    for name in ("Read", TOOL_CANARY, "Read"):
        build.named_tool(
            "claude",
            parent,
            turn_id=turns[1],
            timestamp="2026-08-05T09:02:00+00:00",
            name=name,
        )
    build.named_tool(
        "claude",
        parent,
        turn_id=None,
        timestamp="2026-08-05T09:03:00+00:00",
        name="Read",
    )
    child = build.conversation(
        "claude",
        "claude-child",
        project="alpha",
        machine="laptop",
        models=["claude-haiku-4-5"],
        started_at="2026-08-04T09:05:00+00:00",
        ended_at="2026-08-04T09:20:00+00:00",
    )
    child_turn = build.turn(
        "claude", child, "child-turn", started_at="2026-08-04T09:05:00+00:00"
    )
    build.call(
        "claude",
        child,
        turn_id=child_turn,
        timestamp="2026-08-04T09:06:00+00:00",
        model="claude-haiku-4-5",
        usage=tokens(uncached=10_000, cache_read=10_000, visible=1_000),
    )
    build.subagent(
        "claude",
        machine="laptop",
        parent="claude-parent",
        child="claude-child",
        tokens_used=21_000,
    )
    low_cache = build.conversation(
        "claude",
        "claude-low-cache",
        project="beta",
        machine="desktop",
        models=["claude-sonnet-4-5"],
        started_at="2026-08-10T08:00:00+00:00",
        ended_at="2026-08-10T09:00:00+00:00",
    )
    low_turn = build.turn(
        "claude", low_cache, "low-turn", started_at="2026-08-10T08:00:00+00:00"
    )
    build.call(
        "claude",
        low_cache,
        turn_id=low_turn,
        timestamp="2026-08-10T08:01:00+00:00",
        model="claude-sonnet-4-5",
        usage=tokens(uncached=150_000, cache_read=50_000, visible=2_000),
    )

    # Codex: failed work items and context samples, but no compaction or abort.
    codex = build.conversation(
        "codex",
        "codex-1",
        project="beta",
        machine="laptop",
        models=["gpt-5"],
        started_at="2026-08-06T12:00:00+00:00",
        ended_at="2026-08-06T13:00:00+00:00",
    )
    codex_turn = build.turn(
        "codex", codex, "codex-turn", started_at="2026-08-06T12:00:00+00:00"
    )
    build.call(
        "codex",
        codex,
        turn_id=codex_turn,
        timestamp="2026-08-06T12:01:00+00:00",
        model="gpt-5",
        usage=tokens(
            uncached=30_000, cache_read=90_000, visible=3_000, reasoning=1_000
        ),
    )
    for status in ("completed", "completed", "failed", "in-progress"):
        build.work_item(
            "codex",
            codex,
            turn_id=codex_turn,
            started_at_ms=1_786_017_600_000,
            status=status,
        )
    build.context(
        "codex",
        codex,
        timestamp="2026-08-06T12:02:00+00:00",
        input_tokens=80_000,
        window=100_000,
    )
    build.context(
        "codex",
        codex,
        timestamp="2026-08-06T12:03:00+00:00",
        input_tokens=10_000,
        window=100_000,
    )
    codex_light = build.conversation(
        "codex",
        "codex-2",
        project="alpha",
        machine="desktop",
        models=["gpt-5"],
        started_at="2026-08-07T12:00:00+00:00",
        ended_at="2026-08-07T13:00:00+00:00",
    )
    build.context(
        "codex",
        codex_light,
        timestamp="2026-08-07T12:02:00+00:00",
        input_tokens=79_999,
        window=100_000,
    )

    # Cursor: legacy/incoming normalized activity can contain a status that
    # the current adapter does not qualify as a usage-insight signal.
    cursor = build.conversation(
        "cursor",
        "cursor-1",
        project="alpha",
        machine="laptop",
        models=["auto"],
        started_at="2026-08-08T10:00:00+00:00",
        ended_at="2026-08-08T10:30:00+00:00",
    )
    cursor_turn = build.turn(
        "cursor",
        cursor,
        "cursor-turn",
        started_at="2026-08-08T10:00:00+00:00",
        status="aborted",
    )
    build.call(
        "cursor",
        cursor,
        turn_id=cursor_turn,
        timestamp="2026-08-08T10:01:00+00:00",
        model="auto",
        usage=ZERO,
    )
    return [
        Snapshot.from_dict(snapshot.to_dict()) for snapshot in build.snapshots.values()
    ]


def seed_insights_database(engine: Engine) -> None:
    for snapshot in insight_snapshots():
        ingest_snapshot(engine, snapshot)
    with engine.begin() as connection:
        connection.execute(
            update(IngestionRun).values(ingested_at=FIXED_INGESTION_TIME)
        )


INSIGHTS_CROSSCHECK_FIXTURE = (
    Path(__file__).parent / "fixtures" / "usage_insights_crosscheck.json"
)
# name, since, until, report filters, share-safe
INSIGHTS_CROSSCHECK_CASES: tuple[
    tuple[str, str | None, str | None, ReportFilters, bool], ...
] = (
    ("all", None, None, ReportFilters(), False),
    (
        "window",
        "2026-08-04T00:00:00+00:00",
        "2026-08-08T00:00:00+00:00",
        ReportFilters(),
        False,
    ),
    ("provider", None, None, ReportFilters(providers=("claude",)), False),
    ("declared-without-events", None, None, ReportFilters(providers=("codex",)), False),
    ("undeclared-with-event", None, None, ReportFilters(providers=("cursor",)), False),
    ("project", None, None, ReportFilters(projects=("beta",)), False),
    ("share-safe", None, None, ReportFilters(), True),
)


def insights_crosscheck_case(
    engine: Engine,
    name: str,
    since: str | None,
    until: str | None,
    filters: ReportFilters,
    share_safe: bool,
) -> dict[str, Any]:
    window = ExportWindow(
        since=None if since is None else datetime.fromisoformat(since),
        until=None if until is None else datetime.fromisoformat(until),
    )
    dataset = build_dashboard_dataset(
        engine, share_safe=share_safe, window=window, filters=filters
    )
    # Routing has its own cross-check in report_fixtures.py.
    dataset["meta"].pop("routingPrices", None)
    for call in dataset["modelCalls"]:
        call.pop("routingCacheWrite1h", None)
    # Ingestion runs are ordered by random identifiers; their order is irrelevant.
    dataset["ingestionRuns"].sort(key=lambda run: json.dumps(run, sort_keys=True))
    return {"name": name, "dataset": dataset, "expected": compute_insights(dataset)}


def render_insights_crosscheck_fixture(directory: Path) -> str:
    engine = create_database_engine(directory / "insights-crosscheck.sqlite")
    try:
        seed_insights_database(engine)
        cases = [
            insights_crosscheck_case(engine, *case)
            for case in INSIGHTS_CROSSCHECK_CASES
        ]
        # Datasets built before whole-store evidence fall back to their own records.
        legacy = copy.deepcopy(next(c for c in cases if c["name"] == "window"))
        del legacy["dataset"]["meta"]["insightSignals"]
        del legacy["dataset"]["meta"]["usageSignalCapabilities"]
        legacy["name"] = "window-without-stored-evidence"
        legacy["expected"] = compute_insights(legacy["dataset"])
        cases.append(legacy)
    finally:
        engine.dispose()
    payload = {
        "description": (
            "Generated by tests/insights_fixtures.py from synthetic records. The "
            "analytics tests check that usageInsights over each complete dataset "
            "equals the Python insights report."
        ),
        "cases": cases,
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        INSIGHTS_CROSSCHECK_FIXTURE.write_text(
            render_insights_crosscheck_fixture(Path(temporary)), encoding="utf-8"
        )
