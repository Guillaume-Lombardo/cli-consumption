"""Synthetic multi-provider records for terminal report and cross-check tests."""

from __future__ import annotations

import json
import tempfile
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import delete, update
from sqlalchemy.engine import Engine

from cli_consumption.dashboard import build_dashboard_dataset
from cli_consumption.insights_report import (
    InsightsQuery,
    RoutingQuery,
    aggregate_insights,
)
from cli_consumption.models import Snapshot
from cli_consumption.reporting import ExportWindow, ReportFilters
from cli_consumption.storage import (
    IngestionRun,
    create_database_engine,
    ingest_snapshot,
)
from cli_consumption.usage_report import (
    Breakdown,
    UsageMetrics,
    UsageQuery,
    aggregate_usage,
)

CANARY = "report-canary-7f3a"
PATH_CANARY = "/home/report-canary-user/private/workspace"


def tokens(
    uncached: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
    visible: int = 0,
    reasoning: int = 0,
    unattributed: int = 0,
) -> dict[str, int]:
    input_tokens = uncached + cache_read + cache_write
    output_tokens = visible + reasoning
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cache_read,
        "cache_write_input_tokens": cache_write,
        "uncached_input_tokens": uncached,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": reasoning,
        "visible_output_tokens": visible,
        "unattributed_tokens": unattributed,
        "total_tokens": input_tokens + output_tokens + unattributed,
    }


ZERO = tokens()


class _Builder:
    def __init__(self) -> None:
        self.snapshots: dict[str, Snapshot] = {}
        self.sequences: defaultdict[str, int] = defaultdict(int)

    def snapshot(self, provider: str) -> Snapshot:
        if provider not in self.snapshots:
            self.snapshots[provider] = Snapshot(provider=provider)
        return self.snapshots[provider]

    def conversation(
        self,
        provider: str,
        name: str,
        *,
        project: str,
        machine: str,
        models: list[str],
        started_at: str | None,
        ended_at: str | None,
        event_count: int = 10,
    ) -> str:
        conversation_id = f"{provider}:{CANARY}-{name}"
        self.snapshot(provider).conversations.append(
            {
                "id": conversation_id,
                "provider": provider,
                "external_id": f"{CANARY}-{name}",
                "source_machine": machine,
                "project": project,
                "project_source": "mapping",
                "started_at": started_at,
                "ended_at": ended_at,
                "duration_seconds": None,
                "source": f"{CANARY}:{PATH_CANARY}",
                "models": models,
                "iterations": 0,
                "model_calls": 0,
                "tool_calls": 0,
                "compactions": 0,
                "event_count": event_count,
                "content_hash": "c" * 64,
                **ZERO,
            }
        )
        return conversation_id

    def turn(
        self,
        provider: str,
        conversation_id: str,
        name: str,
        *,
        started_at: str | None,
        status: str = "completed",
    ) -> str:
        turn_id = f"{conversation_id}:{name}"
        self.snapshot(provider).turns.append(
            {
                "id": turn_id,
                "conversation_id": conversation_id,
                "external_id": f"{CANARY}-{name}",
                "started_at": started_at,
                "ended_at": started_at if status != "in-progress" else None,
                "status": status,
                "duration_ms": 1_000 if status != "in-progress" else None,
                "time_to_first_token_ms": None,
                "model_calls": 0,
                "tool_calls": 0,
                **ZERO,
            }
        )
        return turn_id

    def call(
        self,
        provider: str,
        conversation_id: str,
        *,
        turn_id: str | None,
        timestamp: str | None,
        model: str,
        usage: dict[str, int],
    ) -> None:
        self.sequences[conversation_id] += 1
        sequence = self.sequences[conversation_id]
        self.snapshot(provider).model_calls.append(
            {
                "id": f"{conversation_id}:call-{sequence}",
                "conversation_id": conversation_id,
                "turn_id": turn_id,
                "sequence": sequence,
                "timestamp": timestamp,
                "model": model,
                **usage,
            }
        )

    def tool(self, provider: str, conversation_id: str, *, timestamp: str) -> None:
        self.sequences[conversation_id] += 1
        sequence = self.sequences[conversation_id]
        self.snapshot(provider).tool_calls.append(
            {
                "id": f"{conversation_id}:tool-{sequence}",
                "conversation_id": conversation_id,
                "turn_id": None,
                "sequence": sequence,
                "timestamp": timestamp,
                "tool_name": "exec_command",
                "outer_tool_name": "exec_command",
            }
        )


def report_snapshots(*, hostile_project: bool = False) -> list[Snapshot]:
    """Return deterministic records covering every token semantic and edge case."""
    build = _Builder()
    alpha = "alpha\x9b31m\u202e" if hostile_project else "alpha"

    # Additive provider: a completed turn just before UTC midnight, an open turn,
    # an unattached call, and a call outside a later window.
    codex = build.conversation(
        "codex",
        "codex-1",
        project=alpha,
        machine="laptop",
        models=["gpt-x", "gpt-y"],
        started_at="2026-08-03T23:30:00+00:00",
        ended_at="2026-08-05T10:00:00+00:00",
    )
    closed = build.turn(
        "codex", codex, "turn-1", started_at="2026-08-03T23:30:00+00:00"
    )
    open_turn = build.turn(
        "codex",
        codex,
        "turn-2",
        started_at="2026-08-04T08:00:00+00:00",
        status="in-progress",
    )
    late = build.turn("codex", codex, "turn-3", started_at="2026-08-05T09:00:00+00:00")
    build.call(
        "codex",
        codex,
        turn_id=closed,
        timestamp="2026-08-03T23:40:00+00:00",
        model="gpt-x",
        usage=tokens(1_000, 4_000, 500, 300, 200),
    )
    build.call(
        "codex",
        codex,
        turn_id=open_turn,
        timestamp="2026-08-04T08:05:00+00:00",
        model="gpt-x",
        usage=tokens(900, 0, 0, 100),
    )
    build.call(
        "codex",
        codex,
        turn_id=None,
        timestamp="2026-08-04T12:00:00+00:00",
        model="gpt-y",
        usage=tokens(2_000, 1_000, 0, 400, 100, 5),
    )
    build.call(
        "codex",
        codex,
        turn_id=late,
        timestamp="2026-08-05T09:10:00+00:00",
        model="gpt-y",
        usage=tokens(10_000, 30_000, 0, 1_000),
    )
    build.call(
        "codex",
        codex,
        turn_id=None,
        timestamp=None,
        model="gpt-y",
        usage=tokens(77_777),
    )

    claude = build.conversation(
        "claude",
        "claude-1",
        project="beta",
        machine="desktop",
        models=["claude-a"],
        started_at="2026-08-10T09:00:00+00:00",
        ended_at="2026-08-10T10:00:00+00:00",
    )
    claude_turn = build.turn(
        "claude", claude, "turn-1", started_at="2026-08-10T09:00:00+00:00"
    )
    build.call(
        "claude",
        claude,
        turn_id=claude_turn,
        timestamp="2026-08-10T09:01:00+00:00",
        model="claude-a",
        usage=tokens(500, 20_000, 3_000, 800, 0),
    )
    build.tool("claude", claude, timestamp="2026-08-10T09:02:00+00:00")

    copilot = build.conversation(
        "copilot",
        "copilot-1",
        project="beta",
        machine="laptop",
        models=["copilot-m"],
        started_at="2026-08-12T15:00:00+00:00",
        ended_at="2026-08-12T16:00:00+00:00",
    )
    build.turn("copilot", copilot, "turn-1", started_at="2026-08-12T15:00:00+00:00")
    build.call(
        "copilot",
        copilot,
        turn_id=None,
        timestamp=None,
        model="copilot-m",
        usage=tokens(6_000, 2_000, 0, 700, 0),
    )

    crush = build.conversation(
        "crush",
        "crush-1",
        project="gamma",
        machine="desktop",
        models=["crush-m"],
        started_at="2026-08-20T08:00:00+00:00",
        ended_at=None,
    )
    crush_turn = build.turn(
        "crush",
        crush,
        "turn-1",
        started_at="2026-08-20T08:00:00+00:00",
        status="in-progress",
    )
    build.call(
        "crush",
        crush,
        turn_id=crush_turn,
        timestamp="2026-08-20T08:30:00+00:00",
        model="crush-m",
        usage=tokens(9_000, 0, 0, 0),
    )

    cursor = build.conversation(
        "cursor",
        "cursor-1",
        project="gamma",
        machine="laptop",
        models=["unknown"],
        started_at="2026-08-21T11:00:00+00:00",
        ended_at="2026-08-21T11:30:00+00:00",
    )
    cursor_turn = build.turn(
        "cursor", cursor, "turn-1", started_at="2026-08-21T11:00:00+00:00"
    )
    build.call(
        "cursor",
        cursor,
        turn_id=cursor_turn,
        timestamp="2026-08-21T11:01:00+00:00",
        model="unknown",
        usage=ZERO,
    )

    # Dateless conversations: one with an undated turn, one without any activity.
    undated = build.conversation(
        "codex",
        "codex-undated",
        project=alpha,
        machine="laptop",
        models=["gpt-x"],
        started_at=None,
        ended_at=None,
    )
    build.turn("codex", undated, "turn-1", started_at=None)
    build.conversation(
        "codex",
        "codex-empty",
        project=alpha,
        machine="laptop",
        models=[],
        started_at=None,
        ended_at=None,
    )
    return [
        Snapshot.from_dict(snapshot.to_dict()) for snapshot in build.snapshots.values()
    ]


def seed_report_database(engine: Engine, *, hostile_project: bool = False) -> None:
    for snapshot in report_snapshots(hostile_project=hostile_project):
        ingest_snapshot(engine, snapshot)


def seed_total_parity_database(engine: Engine) -> None:
    """Include a copied response and a renormalized subagent with an open turn."""
    build = _Builder()
    stamp = "2026-08-03T23:30:00+00:00"
    parent, child = (
        build.conversation(
            "claude",
            name,
            project="parity",
            machine="local",
            models=["claude-a"],
            started_at=stamp,
            ended_at=stamp,
        )
        for name in ("a-parent", "b-child")
    )
    closed = build.turn("claude", parent, "closed", started_at=stamp)
    opened = build.turn("claude", child, "open", started_at=stamp, status="in-progress")
    undated_call_turn = build.turn("claude", child, "undated-call", started_at=stamp)
    snapshot = build.snapshot("claude")
    snapshot.turns[-1]["duration_ms"] = 3_000
    for conversation, turn in ((parent, closed), (child, opened)):
        build.call(
            "claude",
            conversation,
            turn_id=turn,
            timestamp=stamp,
            model="claude-a",
            usage=tokens(10),
        )
        snapshot.model_calls[-1]["dedup_key"] = "a" * 64
    build.call(
        "claude",
        child,
        turn_id=undated_call_turn,
        timestamp=None,
        model="claude-a",
        usage=tokens(3),
    )
    build.call(
        "claude",
        child,
        turn_id=opened,
        timestamp=stamp,
        model="claude-a",
        usage=tokens(1),
    )
    snapshot.subagents.append(
        {
            "id": "claude:subagent",
            "provider": "claude",
            "source_machine": "local",
            "parent_thread_id": snapshot.conversations[0]["external_id"],
            "child_thread_id": snapshot.conversations[1]["external_id"],
            "status": "in-progress",
            "created_at_ms": None,
            "updated_at_ms": None,
            "agent_role": "worker",
            "tokens_used": 13,
        }
    )
    ingest_snapshot(engine, Snapshot.from_dict(snapshot.to_dict()))
    snapshot.conversations[1]["normalization_version"] = 1
    snapshot.model_calls[-1].update(tokens(7))
    snapshot.subagents[0]["tokens_used"] = 20
    ingest_snapshot(engine, Snapshot.from_dict(snapshot.to_dict()))
    with engine.begin() as connection:
        connection.execute(
            update(IngestionRun).values(ingested_at=FIXED_INGESTION_TIME)
        )


def dateless_untimed_snapshots(*, with_dated: bool = True) -> list[Snapshot]:
    """Untimed counters in conversations without any timestamp."""
    build = _Builder()
    if with_dated:
        dated = build.conversation(
            "codex",
            "dated",
            project="alpha",
            machine="laptop",
            models=["gpt-x"],
            started_at="2026-08-10T09:00:00+00:00",
            ended_at="2026-08-10T10:00:00+00:00",
        )
        build.turn("codex", dated, "turn-1", started_at="2026-08-10T09:00:00+00:00")
    else:
        undated = build.conversation(
            "codex",
            "undated",
            project="alpha",
            machine="laptop",
            models=["gpt-x"],
            started_at=None,
            ended_at=None,
        )
        build.turn("codex", undated, "turn-1", started_at=None)
        build.call(
            "codex",
            undated,
            turn_id=None,
            timestamp=None,
            model="gpt-x",
            usage=tokens(50),
        )
    copilot = build.conversation(
        "copilot",
        "dateless",
        project="beta",
        machine="laptop",
        models=["copilot-m"],
        started_at=None,
        ended_at=None,
    )
    build.call(
        "copilot",
        copilot,
        turn_id=None,
        timestamp=None,
        model="copilot-m",
        usage=tokens(60, 20, 0, 20),
    )
    crush = build.conversation(
        "crush",
        "dateless",
        project="gamma",
        machine="desktop",
        models=["crush-m"],
        started_at=None,
        ended_at=None,
    )
    build.call(
        "crush",
        crush,
        turn_id=None,
        # A snapshot call timestamp never replaces the conversation interval.
        timestamp="2026-08-11T08:00:00+00:00" if with_dated else None,
        model="crush-m",
        usage=tokens(300),
    )
    return [
        Snapshot.from_dict(snapshot.to_dict()) for snapshot in build.snapshots.values()
    ]


def intraday_snapshots() -> list[Snapshot]:
    """Two completed calls on either side of an intraday window start."""
    build = _Builder()
    conversation = build.conversation(
        "codex",
        "intraday",
        project="alpha",
        machine="laptop",
        models=["gpt-x"],
        started_at="2026-08-10T12:00:00+00:00",
        ended_at="2026-08-10T14:30:00+00:00",
    )
    for hour, usage in (("12", tokens(80, 0, 0, 20)), ("14", tokens(150, 0, 0, 50))):
        turn = build.turn(
            "codex",
            conversation,
            f"turn-{hour}",
            started_at=f"2026-08-10T{hour}:00:00+00:00",
        )
        build.call(
            "codex",
            conversation,
            turn_id=turn,
            timestamp=f"2026-08-10T{hour}:05:00+00:00",
            model="gpt-x",
            usage=usage,
        )
    return [
        Snapshot.from_dict(snapshot.to_dict()) for snapshot in build.snapshots.values()
    ]


def midnight_snapshot(*, with_untimed: bool = True) -> Snapshot:
    build = _Builder()
    model = "claude-sonnet-4-5"
    start = "2026-08-03T23:59:00+00:00"
    end = "2026-08-04T00:02:00+00:00"
    conversation = build.conversation(
        "claude",
        "midnight",
        project="alpha",
        machine="laptop",
        models=[model],
        started_at=start,
        ended_at=end,
    )
    turn = build.turn("claude", conversation, "turn-1", started_at=start)
    snapshot = build.snapshot("claude")
    snapshot.turns[-1].update(ended_at=end, duration_ms=180_000)
    for timestamp, total in (
        ("2026-08-03T23:59:30+00:00", 100),
        ("2026-08-04T00:00:00+00:00", 20),
        ("2026-08-04T00:01:00+00:00", 220),
        (None, 30),
    ):
        if timestamp is not None or with_untimed:
            build.call(
                "claude",
                conversation,
                turn_id=turn,
                timestamp=timestamp,
                model=model,
                usage=tokens(uncached=total),
            )

    copied_call = snapshot.model_calls[2]
    copied_call["dedup_key"] = "d" * 64
    replica = build.conversation(
        "claude",
        "midnight-replica",
        project="alpha",
        machine="laptop",
        models=[model],
        started_at=end,
        ended_at=end,
    )
    build.call(
        "claude",
        replica,
        turn_id=None,
        timestamp=end,
        model=model,
        usage=tokens(uncached=220),
    )
    snapshot.model_calls[-1]["dedup_key"] = copied_call["dedup_key"]
    return Snapshot.from_dict(snapshot.to_dict())


def microsecond_snapshots() -> list[Snapshot]:
    """Stored microsecond timestamps just around millisecond boundaries."""
    build = _Builder()
    conversation = build.conversation(
        "codex",
        "microsecond",
        project="alpha",
        machine="laptop",
        models=["gpt-x"],
        started_at="2026-08-10T11:59:59.999500+00:00",
        ended_at="2026-08-10T12:30:00+00:00",
    )
    for name, started, called, usage in (
        (
            "turn-a",
            "2026-08-10T12:00:00.000100+00:00",
            "2026-08-10T12:00:00.000900+00:00",
            tokens(80, 0, 0, 20),
        ),
        (
            "turn-b",
            "2026-08-10T12:00:00.999600+00:00",
            "2026-08-10T12:00:01.000400+00:00",
            tokens(150, 0, 0, 50),
        ),
    ):
        turn = build.turn("codex", conversation, name, started_at=started)
        build.call(
            "codex",
            conversation,
            turn_id=turn,
            timestamp=called,
            model="gpt-x",
            usage=usage,
        )
    return [
        Snapshot.from_dict(snapshot.to_dict()) for snapshot in build.snapshots.values()
    ]


def priced_snapshots() -> list[Snapshot]:
    """Calls to bundled-price models covering every priced and unpriced cause."""
    build = _Builder()
    codex = build.conversation(
        "codex",
        "priced-codex",
        project="alpha",
        machine="laptop",
        models=["gpt-5", "gpt-5-mini"],
        started_at="2026-08-03T10:00:00+00:00",
        ended_at="2026-08-04T12:00:00+00:00",
    )
    for timestamp, model, usage in (
        ("2026-08-03T10:00:00+00:00", "gpt-5", tokens(1_000, 4_000, 0, 300, 200)),
        ("2026-08-04T09:00:00+00:00", "gpt-5-mini", tokens(2_000, 0, 0, 100)),
        # gpt-5 has no cache-write list price: the call stays unpriced.
        ("2026-08-04T10:00:00+00:00", "gpt-5", tokens(500, 0, 200, 50)),
        # Unattributed tokens have no defined price.
        ("2026-08-04T11:00:00+00:00", "gpt-5", tokens(100, 0, 0, 10, 0, 5)),
        # An undated call to a dated alias is still priced.
        (None, "gpt-5-2025-08-07", tokens(3_000)),
    ):
        build.call(
            "codex", codex, turn_id=None, timestamp=timestamp, model=model, usage=usage
        )

    claude = build.conversation(
        "claude",
        "priced-claude",
        project="beta",
        machine="desktop",
        models=["claude-opus-4-5", "claude-haiku-4-5", "claude-sonnet-4-5"],
        started_at="2026-08-04T12:00:00+00:00",
        ended_at="2026-08-05T12:00:00+00:00",
    )
    claude_turn = build.turn(
        "claude", claude, "turn-1", started_at="2026-08-04T12:00:00+00:00"
    )
    build.call(
        "claude",
        claude,
        turn_id=claude_turn,
        timestamp="2026-08-04T12:00:00+00:00",
        model="claude-opus-4-5",
        usage={
            **tokens(500, 20_000, 3_000, 800),
            "cache_write_1h_input_tokens": 1_000,
        },
    )
    for timestamp, model, usage in (
        # A routing prefix resolves to the bundled model.
        (
            "2026-08-04T13:00:00+00:00",
            "anthropic/claude-haiku-4-5",
            tokens(100, 0, 0, 50),
        ),
        # Above the long-context threshold without a verified tier price.
        ("2026-08-05T09:00:00+00:00", "claude-sonnet-4-5", tokens(250_000, 0, 0, 100)),
        ("2026-08-05T10:00:00+00:00", "claude-mystery", tokens(100, 0, 0, 10)),
        # A call without any counter is not a free call.
        ("2026-08-05T11:00:00+00:00", "claude-opus-4-5", ZERO),
    ):
        build.call(
            "claude",
            claude,
            turn_id=None,
            timestamp=timestamp,
            model=model,
            usage=usage,
        )

    gemini = build.conversation(
        "gemini",
        "priced-gemini",
        project="gamma",
        machine="laptop",
        models=["gemini-3.1-pro-preview"],
        started_at="2026-08-06T08:00:00+00:00",
        ended_at="2026-08-06T09:00:00+00:00",
    )
    # A long-context call priced at the verified tier rates.
    build.call(
        "gemini",
        gemini,
        turn_id=None,
        timestamp="2026-08-06T08:30:00+00:00",
        model="gemini-3.1-pro-preview",
        usage=tokens(250_000, 0, 0, 1_000),
    )

    # Known models under non-additive or unavailable token semantics stay unpriced.
    copilot = build.conversation(
        "copilot",
        "priced-copilot",
        project="beta",
        machine="laptop",
        models=["gpt-5"],
        started_at="2026-08-04T15:00:00+00:00",
        ended_at="2026-08-04T16:00:00+00:00",
    )
    build.call(
        "copilot",
        copilot,
        turn_id=None,
        timestamp=None,
        model="gpt-5",
        usage=tokens(6_000, 2_000, 0, 700),
    )
    cursor = build.conversation(
        "cursor",
        "priced-cursor",
        project="gamma",
        machine="desktop",
        models=["claude-opus-4-5"],
        started_at="2026-08-06T10:00:00+00:00",
        ended_at="2026-08-06T10:30:00+00:00",
    )
    build.call(
        "cursor",
        cursor,
        turn_id=None,
        timestamp="2026-08-06T10:01:00+00:00",
        model="claude-opus-4-5",
        usage=ZERO,
    )
    return [
        Snapshot.from_dict(snapshot.to_dict()) for snapshot in build.snapshots.values()
    ]


FIXED_INGESTION_TIME = "2026-09-01T00:00:00.000000+00:00"


def cache_coverage_snapshots() -> list[Snapshot]:
    build = _Builder()
    start = "2026-08-03T10:00:00+00:00"
    for provider, usage in (
        ("aider", tokens(uncached=200)),
        ("codex", tokens(uncached=75, cache_read=25)),
        ("claude", tokens(uncached=100)),
    ):
        conversation = build.conversation(
            provider,
            provider,
            project="cache-project",
            machine="cache-machine",
            models=["cache-model"],
            started_at=start,
            ended_at=start,
        )
        build.call(
            provider,
            conversation,
            turn_id=None,
            timestamp=start,
            model="cache-model",
            usage=usage,
        )
    return [
        Snapshot.from_dict(snapshot.to_dict()) for snapshot in build.snapshots.values()
    ]


def seed_crosscheck_database(engine: Engine, name: str) -> None:
    """Seed one named database with deterministic ingestion-run timestamps."""
    if name == "total-parity":
        seed_total_parity_database(engine)
        return
    snapshots = {
        "main": report_snapshots,
        "dateless-untimed": dateless_untimed_snapshots,
        "all-dateless": lambda: dateless_untimed_snapshots(with_dated=False),
        "intraday": intraday_snapshots,
        "midnight": lambda: [midnight_snapshot()],
        "microsecond": microsecond_snapshots,
        "priced": priced_snapshots,
        "cache-coverage": cache_coverage_snapshots,
    }[name]()
    for snapshot in snapshots:
        ingest_snapshot(engine, snapshot)
    with engine.begin() as connection:
        if name == "all-dateless":
            # Retention can remove every ingestion run, leaving no timestamp at all.
            connection.execute(delete(IngestionRun))
        else:
            connection.execute(
                update(IngestionRun).values(ingested_at=FIXED_INGESTION_TIME)
            )


CROSSCHECK_FIXTURE = Path(__file__).parent / "fixtures" / "usage_report_crosscheck.json"
# name, database, since, until, report filters, dashboard filter, share-safe
CROSSCHECK_CASES: tuple[
    tuple[str, str, str | None, str | None, ReportFilters, dict[str, str], bool], ...
] = (
    ("all-activity", "main", None, None, ReportFilters(), {}, False),
    ("total-parity", "total-parity", None, None, ReportFilters(), {}, False),
    ("cache-partial", "cache-coverage", None, None, ReportFilters(), {}, False),
    (
        "cache-unmeasured",
        "cache-coverage",
        None,
        None,
        ReportFilters(providers=("aider",)),
        {"provider": "aider"},
        False,
    ),
    (
        "cache-zero",
        "cache-coverage",
        None,
        None,
        ReportFilters(providers=("claude",)),
        {"provider": "claude"},
        False,
    ),
    (
        "utc-window",
        "main",
        "2026-08-04T00:00:00+00:00",
        "2026-08-13T00:00:00+00:00",
        ReportFilters(),
        {},
        False,
    ),
    (
        "intraday-window-provider",
        "main",
        "2026-08-04T06:00:00+00:00",
        None,
        ReportFilters(providers=("codex",)),
        {"provider": "codex"},
        False,
    ),
    (
        "until-only-window",
        "main",
        None,
        "2026-08-11T00:00:00+00:00",
        ReportFilters(),
        {},
        False,
    ),
    (
        "model-filter",
        "main",
        None,
        None,
        ReportFilters(models=("gpt-y",)),
        {"model": "gpt-y"},
        False,
    ),
    (
        "project-machine-filter",
        "main",
        None,
        None,
        ReportFilters(projects=("beta",), machines=("laptop",)),
        {"project": "beta", "machine": "laptop"},
        False,
    ),
    ("share-safe", "main", None, None, ReportFilters(), {}, True),
    (
        "share-safe-intraday-window-provider",
        "main",
        "2026-08-04T06:00:00+00:00",
        "2026-08-05T09:05:00+00:00",
        ReportFilters(providers=("codex",)),
        {"provider": "codex"},
        True,
    ),
    ("dateless-untimed", "dateless-untimed", None, None, ReportFilters(), {}, False),
    (
        "dateless-untimed-provider",
        "dateless-untimed",
        None,
        None,
        ReportFilters(providers=("copilot",)),
        {"provider": "copilot"},
        False,
    ),
    (
        "dateless-untimed-share-safe",
        "dateless-untimed",
        None,
        None,
        ReportFilters(),
        {},
        True,
    ),
    ("all-dateless", "all-dateless", None, None, ReportFilters(), {}, False),
    (
        "all-dateless-model-filter",
        "all-dateless",
        None,
        None,
        ReportFilters(models=("copilot-m",)),
        {"model": "copilot-m"},
        False,
    ),
    (
        "intraday-detailed",
        "intraday",
        "2026-08-10T13:00:00+00:00",
        "2026-08-10T22:00:00+00:00",
        ReportFilters(),
        {},
        False,
    ),
    (
        "intraday-share-safe",
        "intraday",
        "2026-08-10T13:00:00+00:00",
        "2026-08-10T22:00:00+00:00",
        ReportFilters(),
        {},
        True,
    ),
    ("midnight", "midnight", None, None, ReportFilters(), {}, False),
    (
        "midnight-after",
        "midnight",
        "2026-08-04T00:00:00+00:00",
        "2026-08-05T00:00:00+00:00",
        ReportFilters(),
        {},
        False,
    ),
    (
        "millisecond-since-inclusive",
        "microsecond",
        "2026-08-10T12:00:00.000+00:00",
        None,
        ReportFilters(),
        {},
        False,
    ),
    (
        "millisecond-since-exclusive",
        "microsecond",
        "2026-08-10T12:00:00.001+00:00",
        None,
        ReportFilters(),
        {},
        False,
    ),
    (
        "millisecond-until-inclusive",
        "microsecond",
        "2026-08-10T11:00:00+00:00",
        "2026-08-10T12:00:00.001+00:00",
        ReportFilters(),
        {},
        False,
    ),
    (
        "millisecond-until-exclusive",
        "microsecond",
        "2026-08-10T11:00:00+00:00",
        "2026-08-10T12:00:00.000+00:00",
        ReportFilters(),
        {},
        False,
    ),
    (
        "millisecond-until-near-second",
        "microsecond",
        None,
        "2026-08-10T12:00:01.000+00:00",
        ReportFilters(),
        {},
        False,
    ),
    ("priced-all", "priced", None, None, ReportFilters(), {}, False),
    ("priced-share-safe", "priced", None, None, ReportFilters(), {}, True),
    (
        "priced-window-provider",
        "priced",
        "2026-08-04T00:00:00+00:00",
        "2026-08-05T00:00:00+00:00",
        ReportFilters(providers=("claude",)),
        {"provider": "claude"},
        False,
    ),
    (
        "priced-model-filter",
        "priced",
        None,
        None,
        ReportFilters(models=("gpt-5",)),
        {"model": "gpt-5"},
        False,
    ),
)


def _cost(metrics: UsageMetrics) -> dict[str, Any]:
    amount = metrics.estimated_cost
    return {
        "amount": None if amount is None else float(amount),
        "pricedCalls": metrics.priced_calls,
        "unpricedCalls": metrics.unpriced_calls,
    }


def _cost_breakdown(
    engine: Engine, query: UsageQuery, breakdown: Breakdown
) -> dict[str, dict[str, Any]]:
    """Sum one report breakdown over every period, keeping exact decimal totals."""
    report = aggregate_usage(
        engine,
        UsageQuery(
            window=query.window,
            filters=query.filters,
            share_safe=query.share_safe,
            breakdown=breakdown,
        ),
    )
    totals: dict[str, list[Any]] = {}
    for row in report.rows:
        for item in row.breakdown:
            entry = totals.setdefault(item.label, [Decimal(0), 0, 0])
            if item.metrics.estimated_cost is not None:
                entry[0] += item.metrics.estimated_cost
            entry[1] += item.metrics.priced_calls
            entry[2] += item.metrics.unpriced_calls
    return {
        label: {
            "amount": float(amount) if priced else None,
            "pricedCalls": priced,
            "unpricedCalls": unpriced,
        }
        for label, (amount, priced, unpriced) in sorted(totals.items())
        # Labels with conversation activity but no call carry no cost row.
        if priced or unpriced
    }


def crosscheck_case(
    engine: Engine,
    name: str,
    since: str | None,
    until: str | None,
    filters: ReportFilters,
    dashboard_filter: dict[str, str],
    share_safe: bool,
) -> dict[str, Any]:
    """Pair one dashboard dataset with the terminal report totals it must match."""
    window = ExportWindow(
        since=None if since is None else datetime.fromisoformat(since),
        until=None if until is None else datetime.fromisoformat(until),
    )
    dataset = build_dashboard_dataset(
        engine, share_safe=share_safe, window=window, filters=filters
    )
    # Ingestion runs are ordered by random identifiers; their order is irrelevant.
    dataset["ingestionRuns"].sort(key=lambda run: json.dumps(run, sort_keys=True))
    query = UsageQuery(window=window, filters=filters, share_safe=share_safe)
    report = aggregate_usage(engine, query)
    totals = report.totals
    assert totals.tokens is not None
    rate = totals.cache_rate
    routing = []
    routing_labels = set()
    if name in {
        "priced-all",
        "priced-window-provider",
        "priced-model-filter",
        "midnight-after",
    }:
        pairs = (
            ("gpt-5", "gpt-5-2025-08-07"),
            ("gpt-5", "gpt-5-mini"),
            ("gpt-5", "gpt-5.4-mini"),
            ("claude-opus-4-5", "anthropic/claude-haiku-4-5"),
            ("claude-opus-4-5", "gpt-5"),
            ("claude-sonnet-4-5", "claude-opus-4-5"),
            ("gemini-3.1-pro-preview", "claude-sonnet-4-5"),
        )
        for source, target in pairs:
            if name == "midnight-after" and source != "claude-sonnet-4-5":
                continue
            if target not in dataset["meta"]["routingPrices"]:
                continue
            if filters.models and source not in filters.models:
                continue
            if not any(row["model"] == source for row in dataset["modelCalls"]):
                continue
            result = aggregate_insights(
                engine,
                InsightsQuery(
                    window=window,
                    filters=filters,
                    routing=RoutingQuery(source, target, Decimal("0.37")),
                ),
            ).routing
            assert result is not None
            routing.append(result)
            routing_labels.update((source, target))
    if "routingPrices" in dataset["meta"]:
        # Only the routing cross-checks need rates. Keep the public catalogue out
        # of the other fixture cases and retain just the exercised price rows.
        dataset["meta"]["routingPrices"] = {
            label: price
            for label, price in dataset["meta"]["routingPrices"].items()
            if label in routing_labels
        }
    return {
        "name": name,
        **({"routing": routing} if routing else {}),
        "dashboardFilter": {
            "provider": dashboard_filter.get("provider", ""),
            "machine": dashboard_filter.get("machine", ""),
            "project": dashboard_filter.get("project", ""),
            "model": dashboard_filter.get("model", ""),
        },
        "dataset": dataset,
        "expected": {
            "conversations": totals.conversations,
            "turns": totals.turns,
            "calls": totals.calls,
            "inputTokens": totals.tokens.input,
            "cacheReadTokens": totals.tokens.cache_read,
            "cacheWriteTokens": totals.tokens.cache_write,
            "outputTokens": totals.tokens.output,
            "reasoningTokens": totals.tokens.reasoning,
            "totalTokens": totals.tokens.total,
            "cacheRatePercent": None if rate is None else round(100 * rate, 6),
            "cacheCoverage": totals.cache_coverage,
            "partialCache": totals.partial_cache,
            "cost": _cost(totals),
            "costBreakdown": {
                breakdown.value: _cost_breakdown(engine, query, breakdown)
                for breakdown in (
                    Breakdown.PROVIDER,
                    Breakdown.PROJECT,
                    Breakdown.MODEL,
                )
            },
            "pricingVersion": report.pricing.version,
        },
    }


def render_crosscheck_fixture(directory: Path) -> str:
    engines: dict[str, Engine] = {}
    cases = []
    try:
        for (
            name,
            database,
            since,
            until,
            filters,
            dashboard_filter,
            share_safe,
        ) in CROSSCHECK_CASES:
            if database not in engines:
                engines[database] = create_database_engine(
                    directory / f"crosscheck-{database}.sqlite"
                )
                seed_crosscheck_database(engines[database], database)
            cases.append(
                crosscheck_case(
                    engines[database],
                    name,
                    since,
                    until,
                    filters,
                    dashboard_filter,
                    share_safe,
                )
            )
    finally:
        for engine in engines.values():
            engine.dispose()
    payload = {
        "description": (
            "Generated by tests/report_fixtures.py from synthetic records. The "
            "analytics tests check that dashboard calculations over each dataset "
            "equal the terminal report totals, estimated costs included."
        ),
        "cases": cases,
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        CROSSCHECK_FIXTURE.write_text(
            render_crosscheck_fixture(Path(temporary)), encoding="utf-8"
        )
