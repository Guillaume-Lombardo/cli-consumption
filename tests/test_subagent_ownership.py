"""Child-owned Claude Code subagent relationships (ADR 0011)."""

from __future__ import annotations

import json
import os
import shutil
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Event
from time import monotonic
from typing import Any

import httpx
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateSchema, DropSchema
from storage_helpers import read_table
from test_claude_adapter import _agent_events, _write_jsonl, transcript

import cli_consumption.adapters.claude as claude_module
from cli_consumption.adapters.claude import ClaudeAdapter
from cli_consumption.api import create_app
from cli_consumption.models import Snapshot
from cli_consumption.storage import (
    TABLES,
    create_database_engine,
    ingest_snapshot,
    initialize_database,
)

CANARY = "privacy canary"
GRAPH_TABLES = [name for name in TABLES if name != "ingestion_runs"]
PROJECT = "-srv-work-acme-service"


def _tables(engine: Engine) -> dict[str, list[dict[str, Any]]]:
    return {name: read_table(engine, name) for name in GRAPH_TABLES}


def _edges(engine: Engine) -> list[tuple[str, str, int | None]]:
    return [
        (row["source_machine"], row["child_thread_id"], row["tokens_used"])
        for row in read_table(engine, "subagents")
    ]


def _children(engine: Engine) -> set[str]:
    return {row["child_thread_id"] for row in read_table(engine, "subagents")}


def _agent(home: Path, agent_id: str, *, session: str = "session-1") -> Path:
    path = home / "projects" / PROJECT / session / "subagents" / f"agent-{agent_id}"
    return _write_jsonl(
        path.with_suffix(".jsonl"),
        _agent_events(agent_id, f"m-{session}-{agent_id}", session_id=session),
    )


def _session(home: Path, session: str, *, extra: bool = False) -> Path:
    events: list[dict[str, Any]] = [
        {
            "type": "user",
            "sessionId": session,
            "uuid": f"{session}-prompt",
            "cwd": "/srv/work/acme/service",
            "timestamp": "2026-08-26T09:00:00Z",
            "message": {"role": "user", "content": CANARY},
        },
        {
            "type": "assistant",
            "sessionId": session,
            "requestId": f"{session}-request",
            "timestamp": "2026-08-26T09:00:01Z",
            "message": {
                "id": f"{session}-message",
                "model": "claude-sonnet-4-5",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 5, "output_tokens": 2},
                "content": [{"type": "text", "text": CANARY}],
            },
        },
    ]
    if extra:
        events.append({**events[0], "uuid": f"{session}-prompt-2"})
    return _write_jsonl(home / "projects" / PROJECT / f"{session}.jsonl", events)


def _collect(
    engine: Engine,
    sources: list[tuple[str, Path]],
    *,
    batched: bool,
) -> None:
    adapter = ClaudeAdapter()
    if not batched:
        ingest_snapshot(engine, adapter.collect(sources))
        return
    for batch in adapter.collect_incrementally(sources):
        ingest_snapshot(
            engine,
            batch.snapshot,
            authoritative_subagent_scopes=batch.authoritative_subagent_scopes,
        )


@pytest.fixture
def one_per_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_module, "INCREMENTAL_CANDIDATES_PER_BATCH", 1)


def _edge(
    machine: str,
    child: str,
    tokens: int = 1,
) -> dict[str, Any]:
    return {
        "id": f"claude:{machine}:{child}",
        "provider": "claude",
        "source_machine": machine,
        "parent_thread_id": "parent",
        "child_thread_id": child,
        "status": "completed",
        "created_at_ms": 1,
        "updated_at_ms": 2,
        "agent_role": "worker",
        "tokens_used": tokens,
    }


def _conversation(
    machine: str,
    external_id: str,
    event_count: int,
) -> dict[str, Any]:
    return {
        "id": f"claude:{external_id}",
        "provider": "claude",
        "external_id": external_id,
        "source_machine": machine,
        "project": "outside-project",
        "project_source": "none",
        "started_at": None,
        "ended_at": None,
        "duration_seconds": None,
        "source": "local-jsonl",
        "models": [],
        "iterations": 0,
        "model_calls": 0,
        "tool_calls": 0,
        "compactions": 0,
        "event_count": event_count,
        "content_hash": f"{event_count:064x}",
        **{
            name: 0
            for name in (
                "input_tokens",
                "cached_input_tokens",
                "cache_write_input_tokens",
                "output_tokens",
                "reasoning_output_tokens",
                "total_tokens",
                "uncached_input_tokens",
                "visible_output_tokens",
                "unattributed_tokens",
            )
        },
    }


def _child(
    machine: str, child: str, event_count: int, *, edge: bool = True
) -> Snapshot:
    snapshot = Snapshot(provider="claude")
    snapshot.conversations.append(_conversation(machine, child, event_count))
    if edge:
        snapshot.subagents.append(_edge(machine, child, event_count))
    return snapshot


@pytest.mark.parametrize("batched", [False, True], ids=["normal", "batched"])
def test_deleted_transcript_keeps_its_relationship_after_richer_collection(
    tmp_path: Path, one_per_batch: None, batched: bool
) -> None:
    home = tmp_path / "claude"
    transcript(home)
    removed = _agent(home, "removed")
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        _collect(engine, [("desktop", home)], batched=batched)
        assert _children(engine) == {"session-1:agent:removed"}

        # Claude Code deletes the transcript after cleanupPeriodDays, while the
        # parent session grows and spawns another subagent.
        removed.unlink()
        transcript(home, extra=True)
        added = _agent(home, "added")
        with added.open("a", encoding="utf-8") as file:
            file.write(f'{{"content": "{CANARY}"\n')
        _collect(engine, [("desktop", home)], batched=batched)

        assert _children(engine) == {
            "session-1:agent:removed",
            "session-1:agent:added",
        }
        stored = {row["external_id"] for row in read_table(engine, "conversations")}
        assert "session-1:agent:removed" in stored
        before = _tables(engine)
        _collect(engine, [("desktop", home)], batched=batched)
        assert _tables(engine) == before
        assert CANARY not in json.dumps(before, default=str)
    finally:
        engine.dispose()


def test_relationship_missed_by_a_previous_version_is_repaired(
    tmp_path: Path,
) -> None:
    home = tmp_path / "claude"
    transcript(home)
    _agent(home, "missed")
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        snapshot = ClaudeAdapter().collect([("desktop", home)])
        # A previous version stored the child but dropped its relationship.
        without_edges = Snapshot.from_dict(snapshot.to_dict())
        without_edges.subagents.clear()
        ingest_snapshot(engine, without_edges)
        assert _children(engine) == set()

        ingest_snapshot(engine, snapshot)

        assert _children(engine) == {"session-1:agent:missed"}
    finally:
        engine.dispose()


def test_equal_rank_legacy_copies_can_repair_the_stored_machines_edge(
    tmp_path: Path,
) -> None:
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        stored = _child("desktop", "child", 2, edge=False)
        stored.conversations[0]["id"] = "claude:legacy:desktop"
        assert ingest_snapshot(engine, stored).written == 1

        mixed = _child("laptop", "child", 2)
        mixed.conversations.extend(stored.conversations)
        mixed.subagents.append(_edge("desktop", "child", 2))
        result = ingest_snapshot(engine, mixed)
        assert (result.written, result.skipped) == (0, 2)
        assert _edges(engine) == [("desktop", "child", 2)]
    finally:
        engine.dispose()


@pytest.mark.parametrize("scopes", [None, frozenset()], ids=["normal", "batched"])
def test_richer_child_without_relationship_removes_it(
    tmp_path: Path, scopes: frozenset[tuple[str, str]] | None
) -> None:
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        ingest_snapshot(engine, _child("desktop", "child", 2))
        assert _edges(engine) == [("desktop", "child", 2)]

        removal = _child("desktop", "child", 3, edge=False)
        result = ingest_snapshot(engine, removal, authoritative_subagent_scopes=scopes)
        assert (result.written, result.skipped) == (1, 0)
        assert _edges(engine) == []

        # Neither a rerun, nor a stale copy, nor a copy from another machine with
        # the same stale rank can restore the removed relationship.
        ingest_snapshot(engine, removal)
        ingest_snapshot(engine, _child("desktop", "child", 2))
        ingest_snapshot(engine, _child("laptop", "child", 2))
        assert _edges(engine) == []
        stored = read_table(engine, "conversations")
        assert [(row["source_machine"], row["event_count"]) for row in stored] == [
            ("desktop", 3)
        ]
    finally:
        engine.dispose()


def test_relationships_require_their_child_copy_and_ignore_scope_authority(
    tmp_path: Path,
) -> None:
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        ingest_snapshot(engine, _child("desktop", "child", 2))

        # Graph-only, mismatched-machine, and orphan relationships carry no
        # child copy, so they cannot create, replace, or remove anything.
        graph_only = Snapshot(provider="claude")
        graph_only.subagents.extend(
            [_edge("desktop", "absent"), _edge("desktop", "child", 99)]
        )
        ingest_snapshot(engine, graph_only)
        mismatched = _child("desktop", "other", 1, edge=False)
        mismatched.subagents.append(_edge("laptop", "other", 1))
        ingest_snapshot(engine, mismatched)
        ingest_snapshot(engine, Snapshot(provider="claude"))
        assert _edges(engine) == [("desktop", "child", 2)]

        ingest_snapshot(
            engine,
            _child("desktop", "new", 1),
            authoritative_subagent_scopes=frozenset(),
        )
        assert _children(engine) == {"child", "new"}
        with pytest.raises(ValueError, match="invalid_snapshot"):
            ingest_snapshot(
                engine,
                Snapshot(provider="claude"),
                authoritative_subagent_scopes=frozenset((("claude", "desktop"),)),
            )
        assert _children(engine) == {"child", "new"}

        forged = _child("desktop", "substituted-child", 3, edge=False)
        forged.conversations[0]["id"] = "claude:child"
        with pytest.raises(ValueError, match="invalid_snapshot"):
            ingest_snapshot(engine, forged)
        assert _edges(engine) == [("desktop", "child", 2), ("desktop", "new", 1)]
    finally:
        engine.dispose()


def test_legacy_child_id_survives_recollection(tmp_path: Path) -> None:
    home = tmp_path / "claude"
    transcript(home)
    _agent(home, "legacy")
    canonical = ClaudeAdapter().collect([("desktop", home)])
    child = next(
        row for row in canonical.conversations if ":agent:" in row["external_id"]
    )
    canonical_id = child["id"]
    legacy_id = "claude:legacy:child"
    legacy = Snapshot.from_dict(canonical.to_dict())
    for row in legacy.conversations:
        if row["id"] == canonical_id:
            row["id"] = legacy_id
            row["event_count"] += 1
    for collection in (
        legacy.turns,
        legacy.model_calls,
        legacy.tool_calls,
        legacy.work_items,
        legacy.context_samples,
        legacy.turn_settings,
        legacy.compaction_events,
    ):
        for row in collection:
            if row["conversation_id"] == canonical_id:
                row["conversation_id"] = legacy_id

    engine = create_database_engine(tmp_path / "legacy.sqlite")
    try:
        ingest_snapshot(engine, legacy)
        stored = _tables(engine)
        assert ingest_snapshot(engine, canonical).written == 0
        assert _tables(engine) == stored

        child["event_count"] += 2
        canonical.subagents[0]["status"] = "failed"
        assert ingest_snapshot(engine, canonical).written == 1
        assert {row["id"] for row in read_table(engine, "conversations")} == {
            "claude:session-1",
            legacy_id,
        }
        assert read_table(engine, "subagents")[0]["status"] == "failed"
        for table in ("turns", "model_calls", "tool_calls"):
            owners = {row["conversation_id"] for row in read_table(engine, table)}
            assert legacy_id in owners
            assert canonical_id not in owners
        stored = _tables(engine)
        assert ingest_snapshot(engine, canonical).written == 0
        assert _tables(engine) == stored
    finally:
        engine.dispose()


def test_failed_edge_insert_rolls_back_child_replacement(tmp_path: Path) -> None:
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        ingest_snapshot(engine, _child("desktop", "child", 1))
        ingest_snapshot(engine, _child("desktop", "other", 1))
        tables = _tables(engine)
        runs = read_table(engine, "ingestion_runs")

        replacement = _child("desktop", "child", 2)
        replacement.subagents[0]["id"] = _edge("desktop", "other")["id"]
        with pytest.raises(IntegrityError):
            ingest_snapshot(engine, replacement)
        assert _tables(engine) == tables
        assert read_table(engine, "ingestion_runs") == runs

        replacement.subagents[0]["id"] = _edge("desktop", "child")["id"]
        assert ingest_snapshot(engine, replacement).written == 1
        assert _edges(engine) == [("desktop", "child", 2), ("desktop", "other", 1)]
    finally:
        engine.dispose()


def test_batched_and_normal_collection_produce_identical_histories(
    tmp_path: Path, one_per_batch: None
) -> None:
    desktop = tmp_path / "desktop"
    laptop = tmp_path / "laptop"
    transcript(desktop)
    first = _agent(desktop, "first")
    _agent(desktop, "second")
    _session(desktop, "other")
    _agent(desktop, "helper", session="other")
    copied = laptop / "projects" / PROJECT / "session-1" / "subagents"
    copied.mkdir(parents=True)
    sources = [("desktop", desktop), ("laptop", laptop)]

    def deleted_transcript() -> None:
        first.unlink()
        transcript(desktop, extra=True)

    def richer_copy_elsewhere() -> None:
        events = _agent_events("second", "m-session-1-second")
        events += _agent_events("second", "m-session-1-second-more")[1:]
        _write_jsonl(copied / "agent-second.jsonl", events)

    def new_subagent() -> None:
        _agent(desktop, "late", session="other")

    def whole_session_deleted() -> None:
        shutil.rmtree(desktop / "projects" / PROJECT / "other")
        (desktop / "projects" / PROJECT / "other.jsonl").unlink()

    steps: list[Callable[[], None]] = [
        lambda: None,
        deleted_transcript,
        richer_copy_elsewhere,
        new_subagent,
        whole_session_deleted,
    ]
    normal = create_database_engine(tmp_path / "normal.sqlite")
    batched = create_database_engine(tmp_path / "batched.sqlite")
    try:
        for step in steps:
            step()
            _collect(normal, sources, batched=False)
            _collect(batched, sources, batched=True)
            assert _tables(batched) == _tables(normal)
        assert _edges(normal) == [
            ("desktop", "other:agent:helper", 10),
            ("desktop", "other:agent:late", 10),
            ("desktop", "session-1:agent:first", 10),
            ("laptop", "session-1:agent:second", 20),
        ]
        # Rerunning either mode, or the other mode, changes nothing.
        expected = _tables(normal)
        for engine in (normal, batched):
            for is_batched in (False, True):
                _collect(engine, sources, batched=is_batched)
                assert _tables(engine) == expected
    finally:
        normal.dispose()
        batched.dispose()


@pytest.mark.anyio
async def test_collector_applies_child_ownership_idempotently(
    tmp_path: Path,
) -> None:
    engine = create_database_engine(tmp_path / "central.sqlite")
    transport = httpx.ASGITransport(app=create_app(engine))
    first = _child("desktop", "kept", 2)
    first.conversations.append(_conversation("desktop", "parent", 1))
    # The child transcript was deleted; only its parent grew.
    later = Snapshot(provider="claude")
    later.conversations.append(_conversation("desktop", "parent", 2))
    later.conversations.append(_conversation("desktop", "new", 1))
    later.subagents.append(_edge("desktop", "new", 1))
    key = str(uuid.uuid4())
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://collector.test"
        ) as client:
            for snapshot, headers in (
                (first, {}),
                (later, {"Idempotency-Key": key}),
                (later, {"Idempotency-Key": key}),
                (later, {}),
            ):
                response = await client.post(
                    "/api/v1/snapshots", json=snapshot.to_dict(), headers=headers
                )
                assert response.status_code == 200
        assert _edges(engine) == [("desktop", "kept", 2), ("desktop", "new", 1)]
        assert len(read_table(engine, "ingestion_runs")) == 3
    finally:
        engine.dispose()


def _race(engine: Engine, snapshots: list[Snapshot]) -> None:
    barrier = Barrier(len(snapshots))

    def ingest(snapshot: Snapshot) -> None:
        barrier.wait(timeout=10)
        ingest_snapshot(engine, snapshot)

    with ThreadPoolExecutor(max_workers=len(snapshots)) as executor:
        for future in [executor.submit(ingest, item) for item in snapshots]:
            future.result()


def _assert_concurrent_relationships_follow_richest_child(
    engine: Engine, rounds: int
) -> None:
    for index in range(rounds):
        child = f"first-copy-{index}"
        _race(engine, [_child("laptop", child, 2), _child("desktop", child, 3)])
        assert [row for row in _edges(engine) if row[1] == child] == [
            ("desktop", child, 3)
        ]

        child = f"same-machine-{index}"
        ingest_snapshot(engine, _child("desktop", child, 1))
        _race(engine, [_child("desktop", child, 0), _child("desktop", child, 3)])
        assert [row for row in _edges(engine) if row[1] == child] == [
            ("desktop", child, 3)
        ]

        child = f"cross-machine-{index}"
        ingest_snapshot(engine, _child("laptop", child, 2, edge=False))
        # An identical laptop copy could fill the missing relationship while a
        # richer desktop copy replaces the child: only the richer one may remain.
        _race(engine, [_child("laptop", child, 2), _child("desktop", child, 3)])
        assert [row for row in _edges(engine) if row[1] == child] == [
            ("desktop", child, 3)
        ]
    conversations = {
        row["external_id"]: (row["source_machine"], row["event_count"])
        for row in read_table(engine, "conversations")
    }
    assert set(conversations.values()) == {("desktop", 3)}


def test_concurrent_sqlite_relationships_follow_richest_child(
    tmp_path: Path,
) -> None:
    engine = create_database_engine(tmp_path / "concurrent.sqlite")
    try:
        _assert_concurrent_relationships_follow_richest_child(engine, rounds=3)
    finally:
        engine.dispose()


@contextmanager
def _postgresql_engine() -> Iterator[Engine]:
    database_url = os.environ.get("TEST_POSTGRESQL_URL")
    if database_url is None:
        pytest.skip("TEST_POSTGRESQL_URL is not configured")
    schema_name = f"cli_consumption_test_{uuid.uuid4().hex}"
    admin_engine = create_database_engine(database_url)
    engine = None
    try:
        with admin_engine.begin() as connection:
            connection.execute(CreateSchema(schema_name))
        engine = create_engine(
            make_url(database_url).update_query_dict(
                {"options": f"-csearch_path={schema_name}"}
            )
        )
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(DropSchema(schema_name, cascade=True, if_exists=True))
        admin_engine.dispose()


def test_concurrent_postgresql_relationships_follow_richest_child() -> None:
    with _postgresql_engine() as engine:
        _assert_concurrent_relationships_follow_richest_child(engine, rounds=10)


def test_postgresql_waiter_reads_child_committed_while_waiting() -> None:
    with _postgresql_engine() as engine:
        initialize_database(engine)
        configured = engine.execution_options(isolation_level="REPEATABLE READ")
        holder_locked = Event()
        waiter_started = Event()
        waiter_pid: int | None = None

        @event.listens_for(configured, "before_cursor_execute")
        def find_waiter(connection, _cursor, statement, *_args):
            nonlocal waiter_pid
            if "pg_advisory_xact_lock(hashtext" in statement and holder_locked.is_set():
                waiter_pid = connection.connection.driver_connection.info.backend_pid
                waiter_started.set()

        @event.listens_for(configured, "after_cursor_execute")
        def hold_lock_until_waiter_blocks(connection, _cursor, statement, *_args):
            if (
                "pg_advisory_xact_lock(hashtext" not in statement
                or holder_locked.is_set()
            ):
                return
            holder_locked.set()
            assert waiter_started.wait(10)
            deadline = monotonic() + 10
            while not connection.exec_driver_sql(
                "SELECT EXISTS (SELECT 1 FROM pg_locks "
                "WHERE pid = %s AND locktype = 'advisory' AND NOT granted)",
                (waiter_pid,),
            ).scalar():
                assert monotonic() < deadline
                Event().wait(0.01)

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(
                ingest_snapshot, configured, _child("laptop", "race", 1)
            )
            assert holder_locked.wait(10)
            second = executor.submit(
                ingest_snapshot, configured, _child("desktop", "race", 2)
            )
            assert first.result().written == second.result().written == 1
        assert _edges(engine) == [("desktop", "race", 2)]
