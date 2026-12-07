"""Synthetic dense stores for insights memory tests and benchmarks."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import insert
from sqlalchemy.engine import Engine

from cli_consumption.storage import (
    CompactionEvent,
    ContextSample,
    Conversation,
    ModelCall,
    ToolCall,
    Turn,
    WorkItem,
    initialize_database,
)
from cli_consumption.timestamps import canonical_timestamp

PROVIDERS = ("claude", "codex", "copilot")
PROJECTS = ("alpha", "beta", "gamma")
MACHINES = ("laptop", "desktop")
MODELS = ("claude-sonnet-4-5", "claude-haiku-4-5", "model-0", "model-1")
TOOLS = ("Read", "Edit", "Bash")


def _tokens(rng: random.Random) -> dict[str, int]:
    reads = rng.choice((0, 0, rng.randrange(0, 200_000)))
    uncached = rng.randrange(0, 200_000)
    output = rng.randrange(0, 5_000)
    return {
        "input_tokens": reads + uncached,
        "cached_input_tokens": reads,
        "cache_write_input_tokens": 0,
        "uncached_input_tokens": uncached,
        "output_tokens": output,
        "reasoning_output_tokens": 0,
        "visible_output_tokens": output,
        "unattributed_tokens": 0,
        "total_tokens": reads + uncached + output,
    }


def seed_dense_database(
    engine: Engine,
    *,
    conversations: int,
    records_per_conversation: int,
    batch: int = 20_000,
) -> int:
    """Insert a realistic, dense store spread over one year; return its records.

    Each conversation gets turns, model calls, tool calls, work items, context
    samples, and compactions in fixed proportions (about 10/40/35/5/8/2 %).
    """
    rng = random.Random(conversations * 1_000 + records_per_conversation)  # noqa: S311 - reproducible test data
    initialize_database(engine)
    start = datetime(2025, 12, 1, tzinfo=UTC)
    pending: dict[Any, list[dict[str, Any]]] = {}
    total = 0

    def add(table: Any, row: dict[str, Any]) -> None:
        nonlocal total
        pending.setdefault(table, []).append(row)
        total += 1
        if sum(len(rows) for rows in pending.values()) >= batch:
            flush()

    def flush() -> None:
        with engine.begin() as connection:
            # Parents first, so foreign keys hold within every batch.
            for table in (Conversation, Turn, ModelCall, ToolCall, WorkItem):
                if pending.get(table):
                    connection.execute(insert(table), pending.pop(table))
            for table, values in list(pending.items()):
                if values:
                    connection.execute(insert(table), values)
            pending.clear()

    for index in range(conversations):
        provider = PROVIDERS[index % 3]
        began = start + timedelta(minutes=index * 365 * 24 * 60 // conversations)
        identifier = f"dense-{index:06d}"
        add(
            Conversation,
            {
                "id": identifier,
                "provider": provider,
                "external_id": f"thread-{index}",
                "source_machine": MACHINES[index % 2],
                "project": PROJECTS[index % 3],
                "project_source": "path",
                "started_at": canonical_timestamp(began),
                "ended_at": canonical_timestamp(began + timedelta(hours=2)),
                "duration_seconds": None,
                "source": "synthetic",
                "models_json": "[]",
                "iterations": 0,
                "model_calls": 0,
                "tool_calls": 0,
                "compactions": 0,
                "event_count": 0,
                "content_hash": "0" * 64,
                **_tokens(rng),
            },
        )
        turn_count = max(1, records_per_conversation // 10)
        for turn_index in range(turn_count):
            add(
                Turn,
                {
                    "id": f"{identifier}:turn-{turn_index}",
                    "conversation_id": identifier,
                    "external_id": f"turn-{turn_index}",
                    "started_at": canonical_timestamp(
                        began + timedelta(seconds=turn_index * 30)
                    ),
                    "ended_at": None,
                    "status": "aborted" if turn_index % 17 == 0 else "completed",
                    "duration_ms": None,
                    "time_to_first_token_ms": None,
                    "model_calls": 0,
                    "tool_calls": 0,
                    **_tokens(rng),
                },
            )
        remaining = records_per_conversation - turn_count
        for record in range(remaining):
            turn_id = f"{identifier}:turn-{record % turn_count}"
            moment = canonical_timestamp(began + timedelta(seconds=record * 7))
            kind = record % 50
            if kind < 22:
                add(
                    ModelCall,
                    {
                        "id": f"{identifier}:call-{record}",
                        "conversation_id": identifier,
                        "turn_id": turn_id,
                        "sequence": record,
                        "timestamp": moment,
                        "model": MODELS[record % 4],
                        "cache_write_1h_input_tokens": None,
                        "dedup_key": None,
                        **_tokens(rng),
                    },
                )
            elif kind < 42:
                add(
                    ToolCall,
                    {
                        "id": f"{identifier}:tool-{record}",
                        "conversation_id": identifier,
                        "turn_id": turn_id,
                        "sequence": record,
                        "timestamp": moment,
                        "tool_name": TOOLS[(record // (turn_count * 6)) % 3],
                        "outer_tool_name": "outer",
                    },
                )
            elif kind < 45:
                add(
                    WorkItem,
                    {
                        "id": f"{identifier}:work-{record}",
                        "conversation_id": identifier,
                        "turn_id": turn_id,
                        "sequence": record,
                        "kind": "command",
                        "tool_name": None,
                        "started_at_ms": int(began.timestamp() * 1000) + record,
                        "completed_at_ms": None,
                        "duration_ms": None,
                        "status": "failed" if record % 7 == 0 else "completed",
                    },
                )
            elif kind < 49:
                add(
                    ContextSample,
                    {
                        "id": f"{identifier}:context-{record}",
                        "conversation_id": identifier,
                        "turn_id": None,
                        "sequence": record,
                        "timestamp": moment,
                        "input_tokens": rng.randrange(0, 200_000),
                        "context_window_tokens": 200_000,
                    },
                )
            else:
                add(
                    CompactionEvent,
                    {
                        "id": f"{identifier}:compaction-{record}",
                        "conversation_id": identifier,
                        "turn_id": None,
                        "sequence": record,
                        "timestamp": moment,
                    },
                )
    flush()
    return total
