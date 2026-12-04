"""Random and adversarial stored records for the SQL insights equivalence tests.

Rows are inserted directly into storage, bypassing snapshot validation where
storage itself allows it: dangling or foreign turn references, duplicate external
keys, replicated calls, null timestamps, tied tool sequences, epochs past year
9999, and token counters whose sums overflow a 64-bit integer. Timestamps stay
canonical, which migration 0003 and snapshot validation guarantee.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import insert
from sqlalchemy.engine import Engine

from cli_consumption.storage import (
    CompactionEvent,
    ContextSample,
    Conversation,
    IngestionRun,
    ModelCall,
    Subagent,
    ToolCall,
    Turn,
    WorkItem,
    initialize_database,
)
from cli_consumption.timestamps import canonical_timestamp

# Additive, untimed (conversation-aggregate and context-snapshot), and unavailable
# token semantics.
PROVIDERS = ("claude", "codex", "copilot", "crush", "cursor")
PROJECTS = ("alpha", "beta", "gamma", "")
MACHINES = ("laptop", "desktop")
# Two priced models, so the routing what-if prices some calls.
MODELS = (
    "claude-sonnet-4-5",
    "claude-haiku-4-5",
    *(f"model-{index}" for index in range(11)),
)
TOOLS = ("Read", "Edit", "Bash")
TURN_STATUSES = ("completed", "aborted", "in-progress", "unknown")
WORK_STATUSES = ("completed", "failed", "in-progress", "unknown")
MAX_BIGINT = 9_223_372_036_854_775_807
BASE = datetime(2026, 7, 27, tzinfo=UTC)
# Last millisecond that ``datetime`` can round to a day, and the first one past it.
LAST_DAY_EPOCH_MS = 253_402_300_799_999
TOKENS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "uncached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "visible_output_tokens",
    "unattributed_tokens",
    "total_tokens",
)


def _instant(rng: random.Random, *, null: float = 0.1) -> str | None:
    if rng.random() < null:
        return None
    offset = timedelta(
        days=rng.randrange(0, 40),
        hours=rng.randrange(0, 24),
        microseconds=rng.choice((0, 999, 1_000, 999_999, rng.randrange(10**6))),
        seconds=rng.randrange(0, 3_600),
    )
    return canonical_timestamp(BASE + offset)


def _epoch(rng: random.Random) -> int | None:
    roll = rng.random()
    if roll < 0.1:
        return None
    if roll < 0.15:
        return rng.choice(
            (LAST_DAY_EPOCH_MS, LAST_DAY_EPOCH_MS + 1, MAX_BIGINT, 0, 86_400_000 - 1)
        )
    instant = BASE + timedelta(
        days=rng.randrange(-2, 42), seconds=rng.randrange(86_400)
    )
    return int(instant.timestamp() * 1000) + rng.randrange(1000)


def _tokens(rng: random.Random, *, huge: bool, cached: bool = True) -> dict[str, int]:
    if huge and rng.random() < 0.3:
        values = {name: rng.randrange(MAX_BIGINT // 2, MAX_BIGINT) for name in TOKENS}
        if not cached:
            values["cached_input_tokens"] = 0
        return values
    reads = rng.choice((0, 0, rng.randrange(0, 200_000))) if cached else 0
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


def seed_random_database(engine: Engine, seed: int, *, size: int = 12) -> None:
    """Insert one random, adversarial store derived from ``seed``."""
    rng = random.Random(seed)  # noqa: S311 - reproducible test data
    huge = seed % 3 == 0
    # Providers that never record a signal, so their values must stay n/a.
    lacking = {
        signal: set(rng.sample(PROVIDERS, rng.randrange(0, 4)))
        for signal in (
            "cache",
            "compaction",
            "aborts",
            "work",
            "pressure",
            "delegation",
            "tools",
        )
    }
    initialize_database(engine)
    rows: dict[Any, list[dict[str, Any]]] = {
        table: []
        for table in (
            Conversation,
            Turn,
            ModelCall,
            ToolCall,
            WorkItem,
            ContextSample,
            CompactionEvent,
            Subagent,
            IngestionRun,
        )
    }
    conversations: list[dict[str, Any]] = []
    turns: list[dict[str, Any]] = []
    for index in range(size):
        provider = rng.choice(PROVIDERS)
        machine = rng.choice(MACHINES)
        # Some conversations share an external key with an earlier one.
        external = (
            conversations[-1]["external_id"]
            if conversations and rng.random() < 0.15
            else f"thread-{rng.randrange(size)}"
        )
        if conversations and rng.random() < 0.15:
            provider = conversations[-1]["provider"]
            machine = conversations[-1]["source_machine"]
        started = _instant(rng, null=0.15)
        ended = _instant(rng, null=0.15)
        if started is not None and ended is not None and ended < started:
            started, ended = ended, started
        conversation = {
            "id": f"conv-{index:03d}-{rng.randrange(1000)}",
            "provider": provider,
            "external_id": external,
            "source_machine": machine,
            "project": rng.choice(PROJECTS),
            "project_source": "path",
            "started_at": started,
            "ended_at": ended,
            "duration_seconds": None,
            "source": "synthetic",
            "models_json": "[]",
            "iterations": 0,
            "model_calls": 0,
            "tool_calls": 0,
            "compactions": 0,
            "event_count": 0,
            "content_hash": "0" * 64,
            **_tokens(rng, huge=False),
        }
        conversations.append(conversation)
        rows[Conversation].append(conversation)
        for turn_index in range(rng.randrange(0, 5)):
            turn = {
                "id": f"{conversation['id']}:turn-{turn_index}",
                "conversation_id": conversation["id"],
                "external_id": f"turn-{turn_index}",
                "started_at": _instant(rng),
                "ended_at": None,
                "status": rng.choice(
                    TURN_STATUSES[:1] + TURN_STATUSES[2:]
                    if provider in lacking["aborts"]
                    else TURN_STATUSES
                ),
                "duration_ms": None,
                "time_to_first_token_ms": None,
                "model_calls": 0,
                "tool_calls": 0,
                **_tokens(rng, huge=False),
            }
            turns.append(turn)
            rows[Turn].append(turn)

    def turn_reference(conversation: dict[str, Any]) -> str | None:
        own = [
            turn["id"]
            for turn in turns
            if turn["conversation_id"] == conversation["id"]
        ]
        roll = rng.random()
        if roll < 0.2 or not turns:
            return None
        if roll < 0.3:
            return "dangling-turn"
        if roll < 0.4:
            return rng.choice(turns)["id"]
        return rng.choice(own) if own else None

    sequence = 0
    dedup_keys = [f"{index:064x}" for index in range(4)]
    for conversation in conversations:
        for _ in range(rng.randrange(0, 8)):
            sequence += 1
            replicated = rng.random() < 0.2
            rows[ModelCall].append(
                {
                    "id": f"{conversation['id']}:call-{sequence}",
                    "conversation_id": conversation["id"],
                    "turn_id": turn_reference(conversation),
                    "sequence": rng.randrange(4),
                    "timestamp": _instant(rng),
                    "model": rng.choice(MODELS),
                    "cache_write_1h_input_tokens": None,
                    "dedup_key": rng.choice(dedup_keys) if replicated else None,
                    # The dashboard's replica sums are SQLite integers; keep them
                    # within range so the reference itself can run.
                    **_tokens(
                        rng,
                        huge=huge and not replicated,
                        cached=conversation["provider"] not in lacking["cache"],
                    ),
                }
            )
        tool_turn = turn_reference(conversation)
        for _ in range(rng.randrange(0, 10)):
            sequence += 1
            if rng.random() < 0.3:
                tool_turn = turn_reference(conversation)
            rows[ToolCall].append(
                {
                    "id": f"{conversation['id']}:tool-{rng.randrange(10**6):06d}",
                    "conversation_id": conversation["id"],
                    "turn_id": (
                        None
                        if conversation["provider"] in lacking["tools"]
                        else tool_turn
                    ),
                    # Ties are ordered by identifier, like the dataset.
                    "sequence": rng.randrange(6),
                    "timestamp": _instant(rng),
                    "tool_name": rng.choice(TOOLS[: rng.choice((1, 2, 3))]),
                    "outer_tool_name": "outer",
                }
            )
        for _ in range(rng.randrange(0, 4)):
            sequence += 1
            rows[WorkItem].append(
                {
                    "id": f"{conversation['id']}:work-{sequence}",
                    "conversation_id": conversation["id"],
                    "turn_id": turn_reference(conversation),
                    "sequence": sequence,
                    "kind": "command",
                    "tool_name": None,
                    "started_at_ms": _epoch(rng),
                    "completed_at_ms": None,
                    "duration_ms": None,
                    "status": rng.choice(
                        WORK_STATUSES[:1] + WORK_STATUSES[2:]
                        if conversation["provider"] in lacking["work"]
                        else WORK_STATUSES
                    ),
                }
            )
        for _ in range(rng.randrange(0, 4)):
            sequence += 1
            window = rng.choice((100_000, 200_000, MAX_BIGINT))
            if conversation["provider"] in lacking["pressure"]:
                break
            rows[ContextSample].append(
                {
                    "id": f"{conversation['id']}:context-{sequence}",
                    "conversation_id": conversation["id"],
                    "turn_id": None,
                    "sequence": sequence,
                    "timestamp": _instant(rng),
                    "input_tokens": rng.choice(
                        (
                            window * 4 // 5,
                            window * 4 // 5 - 1,
                            window * 4 // 5 + 1,
                            window,
                            MAX_BIGINT,
                            rng.randrange(0, 200_000),
                        )
                    ),
                    "context_window_tokens": window,
                }
            )
        for _ in range(rng.randrange(0, 5)):
            sequence += 1
            if conversation["provider"] in lacking["compaction"]:
                break
            rows[CompactionEvent].append(
                {
                    "id": f"{conversation['id']}:compaction-{sequence}",
                    "conversation_id": conversation["id"],
                    "turn_id": None,
                    "sequence": sequence,
                    "timestamp": _instant(rng),
                }
            )
    for index in range(rng.randrange(0, size)):
        parent = rng.choice(conversations)
        child = rng.choice(conversations)
        provider = child["provider"] if rng.random() < 0.8 else "claude"
        if provider in lacking["delegation"]:
            continue
        rows[Subagent].append(
            {
                "id": f"subagent-{index}",
                "provider": provider,
                "source_machine": child["source_machine"],
                "parent_thread_id": parent["external_id"],
                "child_thread_id": (
                    child["external_id"] if rng.random() < 0.8 else "missing"
                ),
                "status": "completed",
                "created_at_ms": _epoch(rng),
                "updated_at_ms": None,
                "agent_role": "worker",
                "tokens_used": None,
            }
        )
    for index in range(rng.randrange(0, 4)):
        rows[IngestionRun].append(
            {
                "id": f"{seed:08d}-0000-0000-0000-{index:012d}",
                "provider": rng.choice(PROVIDERS),
                "ingested_at": _instant(rng, null=0) or "",
                "conversations_received": 0,
                "conversations_written": 0,
                "conversations_skipped": 0,
                "malformed_records": 0,
                "duplicate_conversations": 0,
            }
        )
    with engine.begin() as connection:
        for table, values in rows.items():
            if values:
                connection.execute(insert(table), values)


def random_queries(seed: int) -> list[tuple[Any, ...]]:
    """Return (since, until, providers, projects, machines, share_safe) cases."""
    rng = random.Random(seed * 7 + 1)  # noqa: S311 - reproducible test data

    def bound() -> datetime:
        return BASE + timedelta(
            days=rng.randrange(-3, 43),
            seconds=rng.randrange(86_400),
            microseconds=rng.choice((0, 500, rng.randrange(10**6))),
        )

    cases: list[tuple[Any, ...]] = [
        (None, None, (), (), (), False),
        (None, None, (), (), (), True),
        (None, BASE + timedelta(days=20, microseconds=1), (), (), (), False),
        (BASE + timedelta(days=10), None, (), (), (), True),
    ]
    for _ in range(4):
        since, until = bound(), bound()
        if since > until:
            since, until = until, since
        if since == until:
            until += timedelta(seconds=1)
        shape = rng.randrange(3)
        cases.append(
            (
                since if shape != 2 else None,
                until if shape != 1 else None,
                tuple(rng.sample(PROVIDERS, rng.randrange(0, 3))),
                tuple(rng.sample(PROJECTS, rng.randrange(0, 2))),
                tuple(rng.sample(MACHINES, rng.randrange(0, 2))),
                rng.random() < 0.4,
            )
        )
    return cases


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
                **_tokens(rng, huge=False),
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
                    **_tokens(rng, huge=False),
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
                        **_tokens(rng, huge=False),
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


def reference_routing(
    connection: Any,
    window: Any,
    filters: Any,
    prices: Any,
    query: Any,
) -> tuple[int, int, Decimal, Decimal]:
    """The routing selection before G1L-908, kept as the equivalence reference.

    Returns (calls, priced calls, current cost, simulated cost) without share-safe
    day rounding, exactly as ``simulate_routing`` selected and priced calls.
    """
    from cli_consumption.adapters.registry import ADAPTER_SPECS
    from cli_consumption.pricing import estimate_stored_call, stored_call_tokens
    from cli_consumption.reporting import iter_report_rows
    from cli_consumption.usage_report import UNTIMED_SEMANTICS

    semantics = {spec.name: spec.token_semantics for spec in ADAPTER_SPECS}
    providers = {
        str(row["id"]): str(row["provider"])
        for row in iter_report_rows(
            connection, "conversations", window, filters=filters
        )
    }
    since = None if window.since is None else canonical_timestamp(window.since)
    until = None if window.until is None else canonical_timestamp(window.until)
    turn_starts = (
        {
            str(row["id"]): row["started_at"]
            for row in iter_report_rows(connection, "turns", window, filters=filters)
        }
        if window.bounded
        else {}
    )

    def inside(value: str | None) -> bool:
        return (
            value is not None
            and (since is None or value >= since)
            and (until is None or value < until)
        )

    def turn_selected(turn_id: Any) -> bool:
        if turn_id is None:
            return True
        start = turn_starts.get(str(turn_id))
        if since is None:
            return start is None or until is None or start < until
        return inside(start)

    calls = priced = 0
    current = simulated = Decimal(0)
    for row in iter_report_rows(
        connection, "model_calls", window, filters=filters, include_unreported=True
    ):
        conversation = str(row["conversation_id"])
        if row["model"] != query.source_model or conversation not in providers:
            continue
        kind = semantics.get(providers[conversation], "unavailable")
        if (
            window.bounded
            and kind not in UNTIMED_SEMANTICS
            and not (inside(row["timestamp"]) and turn_selected(row["turn_id"]))
        ):
            continue
        calls += 1
        cost = estimate_stored_call(prices, kind, row)
        alternative = (
            None
            if cost is None
            else prices.call_cost(query.target_model, stored_call_tokens(row))
        )
        if cost is None or alternative is None:
            continue
        priced += 1
        current += cost
        simulated += alternative
    return calls, priced, current, simulated
