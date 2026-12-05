from __future__ import annotations

import json
import shutil
import sqlite3
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import permutations
from pathlib import Path
from threading import Barrier

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine
from storage_helpers import postgresql_engine, read_table
from test_antigravity_adapter import _tool_outcome_copies
from test_opencode_adapter import CANARY, v2_database

from cli_consumption.adapters.opencode import OpenCodeAdapter
from cli_consumption.models import Snapshot, SnapshotValidationError
from cli_consumption.storage import create_database_engine, ingest_snapshot


@pytest.fixture(params=["sqlite", "postgresql"])
def database(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Engine]:
    if request.param == "postgresql":
        with postgresql_engine() as engine:
            yield engine
    else:
        engine = create_database_engine(tmp_path / "usage.sqlite")
        try:
            yield engine
        finally:
            engine.dispose()


@pytest.fixture
def copies(tmp_path: Path) -> tuple[Snapshot, Snapshot]:
    complete = tmp_path / "complete"
    running = tmp_path / "running"
    path = v2_database(complete)
    running.mkdir()
    running_copy = running / path.name
    shutil.copyfile(path, running_copy)
    with closing(sqlite3.connect(running_copy)) as connection, connection:
        connection.execute(
            "UPDATE session_message SET data = ? WHERE id = 'msg_compaction'",
            (
                json.dumps(
                    {"status": "running", "tokens": {"input": 6}, "text": CANARY}
                ),
            ),
        )
    adapter = OpenCodeAdapter()
    older = adapter.collect([("desktop", running)])
    richer = adapter.collect([("laptop", complete)])
    for sources in [
        [("desktop", running), ("laptop", complete)],
        [("laptop", complete), ("desktop", running)],
    ]:
        assert adapter.collect(sources).conversations == richer.conversations
    assert CANARY not in str(older.to_dict())
    assert CANARY not in str(richer.to_dict())
    assert (
        older.conversations[0]["event_count"] == richer.conversations[0]["event_count"]
    )
    # Deliberately give the less complete version the strongest possible digest.
    older.conversations[0]["content_hash"] = "f" * 64
    richer.conversations[0]["content_hash"] = "0" * 64
    return older, richer


@pytest.mark.parametrize("richer_first", [False, True])
def test_antigravity_prefers_terminal_tool_evidence(
    database: Engine, tmp_path: Path, richer_first: bool
) -> None:
    incomplete, complete = _tool_outcome_copies(tmp_path)
    # Make the hash tiebreaker favor the incomplete copy.
    incomplete.conversations[0]["content_hash"] = "f" * 64
    complete.conversations[0]["content_hash"] = "0" * 64
    first, second = (complete, incomplete) if richer_first else (incomplete, complete)
    assert ingest_snapshot(database, first).written == 1
    assert ingest_snapshot(database, second).written == int(not richer_first)
    assert ingest_snapshot(database, incomplete).skipped == 1
    assert read_table(database, "tool_calls")[1]["outcome"] == "completed"


@pytest.mark.parametrize("richer_first", [False, True])
def test_equal_event_count_prefers_completed_compaction(
    database: Engine, copies: tuple[Snapshot, Snapshot], richer_first: bool
) -> None:
    older, richer = copies
    first, second = (richer, older) if richer_first else (older, richer)
    assert ingest_snapshot(database, first).written == 1
    assert ingest_snapshot(database, second).written == int(not richer_first)
    assert read_table(database, "conversations")[0]["total_tokens"] == 188
    assert read_table(database, "conversations")[0]["source_machine"] == "laptop"
    assert len(read_table(database, "model_calls")) == 3
    assert CANARY not in str(read_table(database, "conversations"))


def test_replay_preserves_copy_and_receipt(
    database: Engine, copies: tuple[Snapshot, Snapshot]
) -> None:
    _, richer = copies
    key = str(uuid.uuid4())
    first = ingest_snapshot(database, richer, idempotency_key=key)
    writes: list[str] = []

    @event.listens_for(database, "before_cursor_execute")
    def capture_writes(_conn, _cursor, statement, *_args):
        if statement.startswith(("UPDATE", "INSERT", "DELETE")):
            writes.append(statement)

    assert ingest_snapshot(database, richer, idempotency_key=key) == first
    assert writes == []

    result = ingest_snapshot(database, richer)
    assert (result.written, result.skipped) == (0, 1)
    assert all(
        statement.startswith(
            (
                "INSERT INTO ingestion_runs",
                "INSERT INTO subagent_scopes",
                "UPDATE subagent_scopes",
            )
        )
        for statement in writes
    )


@pytest.mark.parametrize("newer_first", [False, True])
def test_newer_activity_can_lower_counters(
    database: Engine, copies: tuple[Snapshot, Snapshot], newer_first: bool
) -> None:
    newer, older = copies
    newer.conversations[0]["ended_at"] = "2026-09-11T12:00:49+02:00"
    older.conversations[0]["ended_at"] = "2026-09-11T10:00:48Z"
    first, second = (newer, older) if newer_first else (older, newer)
    ingest_snapshot(database, first)
    ingest_snapshot(database, second)
    stored = read_table(database, "conversations")[0]
    assert stored["ended_at"] == "2026-09-11T10:00:49.000000+00:00"
    assert stored["total_tokens"] == 178


def test_concurrent_cross_machine_first_writes_converge(
    database: Engine, copies: tuple[Snapshot, Snapshot]
) -> None:
    barrier = Barrier(2)

    def ingest(snapshot: Snapshot) -> None:
        barrier.wait(timeout=10)
        ingest_snapshot(database, snapshot)

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(ingest, copies))
    assert read_table(database, "conversations")[0]["total_tokens"] == 188
    assert len(read_table(database, "model_calls")) == 3


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("event_count", True),
        ("total_tokens", 2**63),
        ("ended_at", CANARY),
        ("content_hash", CANARY),
    ],
)
def test_adversarial_rank_input_cannot_replace_copy(
    database: Engine, copies: tuple[Snapshot, Snapshot], field: str, value: object
) -> None:
    older, richer = copies
    ingest_snapshot(database, older)
    richer.conversations[0][field] = value
    with pytest.raises(SnapshotValidationError) as error:
        ingest_snapshot(database, richer)
    assert CANARY not in str(error.value)
    assert read_table(database, "conversations")[0]["total_tokens"] == 178


def test_same_content_hash_can_refresh_changed_normalized_counters(
    database: Engine, copies: tuple[Snapshot, Snapshot]
) -> None:
    older, richer = copies
    richer.conversations[0]["content_hash"] = older.conversations[0]["content_hash"]
    ingest_snapshot(database, older)
    assert ingest_snapshot(database, richer).written == 1
    assert ingest_snapshot(database, older).skipped == 1
    assert read_table(database, "conversations")[0]["total_tokens"] == 188


def test_equal_count_replacement_preserves_scope_owned_relationships(
    database: Engine, copies: tuple[Snapshot, Snapshot]
) -> None:
    older, richer = copies
    richer.conversations[0]["source_machine"] = "desktop"
    older.subagents.append(
        {
            "id": "opencode:desktop:worker",
            "provider": "opencode",
            "source_machine": "desktop",
            "parent_thread_id": "ses_test",
            "child_thread_id": "worker",
            "status": "completed",
            "created_at_ms": 1,
            "updated_at_ms": 2,
            "agent_role": "worker",
            "tokens_used": 3,
        }
    )
    ingest_snapshot(database, older)
    assert ingest_snapshot(database, richer).written == 1
    assert [row["id"] for row in read_table(database, "subagents")] == [
        "opencode:desktop:worker"
    ]


def test_opencode_three_copies_converge_with_separate_ingestion(
    tmp_path: Path, database: Engine
) -> None:
    roots = [tmp_path / name for name in ("running", "completed", "short")]
    paths = [v2_database(root) for root in roots]
    with closing(sqlite3.connect(paths[0])) as connection, connection:
        connection.execute(
            "UPDATE session_message SET data = ? WHERE id = 'msg_compaction'",
            (json.dumps({"status": "running", "tokens": {"input": 7}}),),
        )
    with closing(sqlite3.connect(paths[2])) as connection, connection:
        connection.execute("DELETE FROM session_message WHERE id = 'msg_user_2'")
        connection.executemany(
            "INSERT INTO session_part SELECT message_id, session_id, ordinal + ?, "
            "type, call_id, time_created, time_updated, data "
            "FROM session_part WHERE ordinal = 0",
            [(offset,) for offset in range(10, 20)],
        )
    adapter = OpenCodeAdapter()
    sources = [(root.name, root) for root in roots]
    for order in permutations(sources):
        assert (
            adapter.collect(list(order)).conversations[0]["source_machine"]
            == "completed"
        )
    for source in reversed(sources):
        ingest_snapshot(database, adapter.collect([source]))
    assert read_table(database, "conversations")[0]["source_machine"] == "completed"


@pytest.mark.parametrize("later_tool", [False, True])
def test_opencode_assistant_finishes_at_provider_update_time(
    tmp_path: Path, database: Engine, later_tool: bool
) -> None:
    sources = [(name, tmp_path / name) for name in ("running", "completed")]
    for machine, path in sources:
        provider_db = v2_database(path)
        message = {"tokens": {"input": 2, "reasoning": 1}}
        if machine == "completed":
            message["finish"] = "stop"
        with closing(sqlite3.connect(provider_db)) as connection, connection:
            connection.execute(
                "UPDATE session_message SET data = ?, time_updated = time_created + ? "
                "WHERE id = 'msg_assistant_2'",
                (json.dumps(message), 500 if machine == "completed" else 0),
            )
            if later_tool:
                connection.execute(
                    "UPDATE session_part SET time_updated = 1777114812000 "
                    "WHERE call_id = 'call_subagent'"
                )
    adapter = OpenCodeAdapter()
    assert adapter.collect(sources).turns[-1]["status"] == "completed"
    assert adapter.collect(sources[::-1]).turns[-1]["status"] == "completed"
    running, completed = [adapter.collect([source]) for source in sources]
    assert running.turns[-1]["status"] == "in-progress"
    assert (
        running.conversations[0]["ended_at"] == completed.conversations[0]["ended_at"]
    ) == later_tool
    assert (
        running.conversations[0]["total_tokens"]
        == completed.conversations[0]["total_tokens"]
    )
    running.conversations[0]["content_hash"] = "f" * 64
    completed.conversations[0]["content_hash"] = "0" * 64
    ingest_snapshot(database, running)
    assert ingest_snapshot(database, completed).written == 1
    assert ingest_snapshot(database, running).skipped == 1
    assert read_table(database, "turns")[-1]["status"] == "completed"


@pytest.mark.parametrize("order", list(permutations(("a", "b", "c"))))
def test_opencode_shared_latest_start_prefers_more_terminal_turns(
    tmp_path: Path, database: Engine, order: tuple[str, str, str]
) -> None:
    sources = []
    for machine in order:
        path = tmp_path / machine
        sources.append((machine, path))
        with closing(sqlite3.connect(v2_database(path))) as connection, connection:
            connection.execute(
                "UPDATE session_message SET time_created = ("
                "SELECT time_created FROM session_message WHERE id = 'msg_user_1'"
                ") WHERE id = 'msg_user_2'"
            )
            for identifier, complete in (
                ("msg_assistant_1", machine in ("a", "c")),
                ("msg_assistant_2", machine in ("b", "c")),
            ):
                stored = connection.execute(
                    "SELECT data FROM session_message WHERE id = ?", (identifier,)
                ).fetchone()[0]
                message = json.loads(stored)
                message.pop("error", None)
                message.pop("finish", None)
                message["time"].pop("completed", None)
                if complete:
                    message["finish"] = "stop"
                connection.execute(
                    "UPDATE session_message SET data = ? WHERE id = ?",
                    (json.dumps(message), identifier),
                )
            connection.execute(
                "UPDATE session_part SET time_updated = 1777114812000 "
                "WHERE call_id = 'call_subagent'"
            )

    adapter = OpenCodeAdapter()
    assert adapter.collect(sources).conversations[0]["source_machine"] == "c"
    end_times = set()
    for source in sources:
        snapshot = adapter.collect([source])
        assert len({turn["started_at"] for turn in snapshot.turns}) == 1
        assert [turn["status"] for turn in snapshot.turns] == {
            "a": ["completed", "in-progress"],
            "b": ["in-progress", "completed"],
            "c": ["completed", "completed"],
        }[source[0]]
        end_times.add(snapshot.conversations[0]["ended_at"])
        snapshot.conversations[0]["content_hash"] = (
            "0" * 64 if source[0] == "c" else "f" * 64
        )
        if source[0] != "a":
            snapshot.turns.reverse()
        ingest_snapshot(database, snapshot)
    assert len(end_times) == 1
    assert read_table(database, "conversations")[0]["source_machine"] == "c"
    assert [turn["status"] for turn in read_table(database, "turns")] == [
        "completed",
        "completed",
    ]


def test_equal_terminal_counts_prefer_known_ends_at_latest_start(
    database: Engine, copies: tuple[Snapshot, Snapshot]
) -> None:
    _, original = copies
    incomplete = Snapshot.from_dict(original.to_dict())
    incomplete.conversations[0]["content_hash"] = "f" * 64
    original.conversations[0]["content_hash"] = "0" * 64
    for copy in (original, incomplete):
        for turn in copy.turns:
            turn["started_at"] = None
    incomplete.turns[-1]["ended_at"] = None
    incomplete.turns[-1]["duration_ms"] = None
    ingest_snapshot(database, incomplete)
    assert ingest_snapshot(database, original).written == 1
    assert ingest_snapshot(database, incomplete).skipped == 1
