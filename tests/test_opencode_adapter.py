from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from storage_helpers import postgresql_engine, read_table
from typer.testing import CliRunner

from cli_consumption.adapters import _shared
from cli_consumption.adapters._shared import (
    MAX_PROVIDER_SQLITE_FIELD_BYTES,
    ProviderDataLimitError,
)
from cli_consumption.adapters.opencode import OpenCodeAdapter, _timestamp
from cli_consumption.adapters.registry import diagnose_provider, resolve_adapter_spec
from cli_consumption.api import create_app
from cli_consumption.cli import app
from cli_consumption.dashboard import generate_dashboard
from cli_consumption.exporting import export_csv
from cli_consumption.insights_report import InsightsQuery, aggregate_insights
from cli_consumption.models import Snapshot, SnapshotValidationError
from cli_consumption.retention import retain_before
from cli_consumption.schema import downgrade_database, upgrade_database
from cli_consumption.snapshot_extraction import extract_snapshots
from cli_consumption.storage import (
    TABLES,
    create_database_engine,
    ingest_snapshot,
)

CANARY = "privacy canary secret"


def database(home: Path, *, extra: bool = False, malformed: bool = False) -> Path:
    path = home / "opencode.db"
    home.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY,
            directory TEXT NOT NULL,
            title TEXT NOT NULL,
            metadata TEXT,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL
        );
        CREATE TABLE session_message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            type TEXT NOT NULL,
            seq INTEGER NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        """
    )
    connection.execute(
        "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?)",
        (
            "ses_test",
            "/srv/work/acme/service",
            CANARY,
            json.dumps({"secret": CANARY}),
            1_777_114_800_000,
            1_777_114_812_000 if extra else 1_777_114_811_000,
        ),
    )
    messages: list[tuple[str, str, int, int, dict[str, Any]]] = [
        (
            "msg_user_1",
            "user",
            1,
            1_777_114_800_000,
            {"text": CANARY, "files": [{"path": CANARY}]},
        ),
        (
            "msg_assistant_1",
            "assistant",
            2,
            1_777_114_801_000,
            {
                "agent": "build",
                "model": {"providerID": "anthropic", "id": "claude-sonnet-4-6"},
                "content": [
                    {"type": "text", "id": "part_text", "text": CANARY},
                    {
                        "type": "tool",
                        "id": "part_tool",
                        "name": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": CANARY},
                            "content": [{"type": "text", "text": CANARY}],
                            "structured": {"output": CANARY},
                        },
                        "time": {
                            "created": 1_777_114_801_500,
                            "completed": 1_777_114_802_000,
                        },
                    },
                ],
                "finish": "tool-calls",
                "tokens": {
                    "input": 100,
                    "output": 20,
                    "reasoning": 5,
                    "cache": {"read": 40, "write": 10},
                },
                "time": {
                    "created": 1_777_114_801_000,
                    "completed": 1_777_114_802_000,
                },
                "metadata": {"secret": CANARY},
            },
        ),
        (
            "msg_compaction",
            "compaction",
            3,
            1_777_114_803_000,
            {"reason": "auto", "summary": CANARY, "recent": CANARY},
        ),
        (
            "msg_user_2",
            "user",
            4,
            1_777_114_810_000,
            {"text": CANARY, "files": []},
        ),
        (
            "msg_assistant_2",
            "assistant",
            5,
            1_777_114_811_000,
            {
                "model": {"providerID": "openai", "id": "gpt-5"},
                "content": [{"type": "text", "id": "part", "text": CANARY}],
                "tokens": {
                    "input": 2,
                    "output": 0,
                    "reasoning": 1,
                    "cache": {"read": 0, "write": 0},
                },
                "error": {"type": "unknown", "message": CANARY},
                "time": {
                    "created": 1_777_114_811_000,
                    "completed": 1_777_114_811_500,
                },
            },
        ),
    ]
    if extra:
        messages.append(
            (
                "msg_system",
                "system",
                6,
                1_777_114_812_000,
                {"text": CANARY},
            )
        )
    connection.executemany(
        "INSERT INTO session_message "
        "(id, session_id, type, seq, time_created, time_updated, data) "
        "VALUES (?, 'ses_test', ?, ?, ?, ?, ?)",
        [
            (identifier, kind, sequence, timestamp, timestamp, json.dumps(data))
            for identifier, kind, sequence, timestamp, data in messages
        ],
    )
    if malformed:
        connection.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "msg_bad_json",
                "ses_test",
                "assistant",
                99,
                1_777_114_899_000,
                1_777_114_899_000,
                "not-json",
            ),
        )
    connection.commit()
    connection.close()
    return path


def current_database(home: Path, *, malformed: bool = False) -> Path:
    path = home / "opencode.db"
    home.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY,
            directory TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL
        );
        CREATE TABLE message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        CREATE TABLE part (
            id TEXT PRIMARY KEY,
            message_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        CREATE TABLE session_message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            type TEXT NOT NULL,
            seq INTEGER NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        """
    )
    connection.execute(
        "INSERT INTO session VALUES (?, ?, ?, ?)",
        (
            "ses_current",
            "/srv/work/acme/service",
            1_777_114_800_000,
            1_777_114_812_000,
        ),
    )
    messages = [
        (
            "msg_user_1",
            1_777_114_800_000,
            {
                "role": "user",
                "time": {"created": 1_777_114_800_000},
                "agent": "build",
                "model": {
                    "providerID": "anthropic",
                    "modelID": "claude-sonnet-4-6",
                },
                "system": CANARY,
            },
        ),
        (
            "msg_assistant_1",
            1_777_114_801_000,
            {
                "id": "msg_payload_id_must_not_be_used_as_model",
                "role": "assistant",
                "parentID": "msg_user_1",
                "providerID": "anthropic",
                "modelID": "claude-sonnet-4-6",
                "finish": "tool-calls",
                "tokens": {
                    "total": 180,
                    "input": 100,
                    "output": 20,
                    "reasoning": 5,
                    "cache": {"read": 40, "write": 10},
                },
                "time": {
                    "created": 1_777_114_801_000,
                    "completed": 1_777_114_802_000,
                },
                "path": {"cwd": CANARY, "root": CANARY},
            },
        ),
        (
            "msg_user_2",
            1_777_114_810_000,
            {
                "role": "user",
                "time": {"created": 1_777_114_810_000},
                "agent": "build",
                "model": {"providerID": "openai", "modelID": "gpt-5"},
            },
        ),
        (
            "msg_assistant_2",
            1_777_114_811_000,
            {
                "role": "assistant",
                "parentID": "msg_user_2",
                "providerID": "openai",
                "modelID": "gpt-5",
                "tokens": {
                    "total": 3,
                    "input": 2,
                    "output": 0,
                    "reasoning": 1,
                    "cache": {"read": 0, "write": 0},
                },
                "time": {
                    "created": 1_777_114_811_000,
                    "completed": 1_777_114_811_500,
                },
            },
        ),
    ]
    connection.executemany(
        "INSERT INTO message VALUES (?, 'ses_current', ?, ?, ?)",
        [
            (identifier, timestamp, timestamp, json.dumps(data))
            for identifier, timestamp, data in messages
        ],
    )
    parts = [
        (
            "prt_tool",
            "msg_assistant_1",
            1_777_114_801_500,
            {
                "type": "tool",
                "callID": "call_1",
                "tool": "bash",
                "state": {
                    "status": "completed",
                    "input": {"command": CANARY},
                    "output": CANARY,
                    "time": {
                        "start": 1_777_114_801_500,
                        "end": 1_777_114_802_000,
                    },
                },
            },
        ),
        (
            "prt_compaction",
            "msg_user_2",
            1_777_114_810_000,
            {"type": "compaction", "auto": True, "summary": CANARY},
        ),
    ]
    connection.executemany(
        "INSERT INTO part VALUES (?, ?, 'ses_current', ?, ?, ?)",
        [
            (identifier, message_id, timestamp, timestamp, json.dumps(data))
            for identifier, message_id, timestamp, data in parts
        ],
    )
    connection.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "evt_agent",
            "ses_current",
            "agent-switched",
            1,
            1_777_114_800_000,
            1_777_114_800_000,
            json.dumps({"agent": CANARY}),
        ),
    )
    if malformed:
        connection.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            (
                "prt_bad",
                "msg_assistant_1",
                "ses_current",
                1_777_114_899_000,
                1_777_114_899_000,
                "not-json",
            ),
        )
    connection.commit()
    connection.close()
    return path


def v2_database(home: Path) -> Path:
    path = database(home)
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            ALTER TABLE session RENAME TO session_v2;
            ALTER TABLE session_v2 ADD COLUMN parent_id TEXT;
            ALTER TABLE session_v2 ADD COLUMN fork_session_id TEXT;
            CREATE TABLE session_part (
                message_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                type TEXT NOT NULL,
                call_id TEXT,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY (message_id, ordinal)
            );
            CREATE TABLE event (
                id TEXT PRIMARY KEY,
                aggregate_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                created INTEGER NOT NULL,
                type TEXT NOT NULL,
                data TEXT NOT NULL,
                UNIQUE (aggregate_id, seq)
            );
            """
        )
        assistant = json.loads(
            connection.execute(
                "SELECT data FROM session_message WHERE id = 'msg_assistant_1'"
            ).fetchone()[0]
        )
        shell = assistant["content"][1]
        shell.update(id="call%3Ashell", name="shell")
        shell["state"].update(status="completed", content=CANARY)
        assistant["content"].append(
            {"type": "tool", "id": "call_patch", "name": "patch"}
        )
        connection.execute(
            "UPDATE session_message SET data = ? WHERE id = 'msg_assistant_1'",
            (json.dumps(assistant),),
        )
        parts = [
            (
                "call%3Ashell",
                {key: value for key, value in shell.items() if key != "id"},
            ),
            (
                "call_subagent",
                {"name": "subagent", "state": {"status": "error", "error": CANARY}},
            ),
        ]
        connection.executemany(
            "INSERT INTO session_part VALUES "
            "('msg_assistant_1', 'ses_test', ?, 'tool', ?, "
            "1777114801500, 1777114802000, ?)",
            [
                (ordinal, call_id, json.dumps(part))
                for ordinal, (call_id, part) in enumerate(parts)
            ],
        )
        usage = {"input": 7, "output": 3}
        connection.execute(
            "UPDATE session_message SET data = ? WHERE id = 'msg_compaction'",
            (json.dumps({"status": "completed", "summary": CANARY, "tokens": usage}),),
        )
        _usage_event(connection, 1, "compaction", usage)
    connection.close()
    return path


def _usage_event(
    connection: sqlite3.Connection,
    sequence: int,
    source: str,
    tokens: dict[str, Any],
    *,
    session: str = "ses_test",
) -> None:
    data = {
        "sessionID": session,
        "source": source,
        "tokens": tokens,
        "cost": 123.45,
        "extra": CANARY,
        "model": {"id": CANARY},
    }
    connection.execute(
        "INSERT INTO event VALUES (?, ?, ?, ?, 'session.usage.recorded.1', ?)",
        (
            f"event_{sequence}",
            session,
            sequence,
            1_777_114_820_000 + sequence,
            json.dumps(data),
        ),
    )


@pytest.mark.parametrize("with_messages", [False, True])
def test_v2_counts_title_and_generate_without_recounting_compaction(
    tmp_path: Path, with_messages: bool
) -> None:
    path = v2_database(tmp_path)
    with closing(sqlite3.connect(path)) as connection, connection:
        if not with_messages:
            connection.execute("DELETE FROM session_message")
        # Two distinct operations may report identical usage.
        tokens = {
            "input": 7,
            "output": 3,
            "reasoning": 1,
            "cache": {"read": 2, "write": 3},
        }
        _usage_event(connection, 2, "title", tokens)
        _usage_event(connection, 3, "generate", tokens)
        _usage_event(connection, 4, "generate", tokens, session="ses_unrelated")

    snapshot = OpenCodeAdapter().collect([("machine", tmp_path)])
    conversation = snapshot.conversations[0]
    assert conversation["total_tokens"] == (188 if with_messages else 0) + 32
    assert conversation["model_calls"] == (3 if with_messages else 0) + 2
    assert conversation["ended_at"] == "2026-04-25T11:00:20.003000+00:00"
    assert snapshot.malformed_records == 0
    for call in snapshot.model_calls[-2:]:
        assert call["model"] == "unknown"
        assert call["turn_id"] is None
        assert call["input_tokens"] == 12
        assert call["output_tokens"] == 4
    if with_messages:
        assert snapshot.turns[0]["total_tokens"] == 185
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_v2_ignores_invalid_and_unrelated_usage_events(tmp_path: Path) -> None:
    path = v2_database(tmp_path)
    with closing(sqlite3.connect(path)) as connection, connection:
        _usage_event(
            connection, 2, "title", {"input": True, "output": -1, "reasoning": "3"}
        )
        _usage_event(connection, 3, "generate", {"input": 25}, session="ses_unrelated")
        connection.execute("UPDATE event SET aggregate_id = 'ses_test' WHERE seq = 3")
        _usage_event(connection, 4, CANARY, {"input": 25})
        _usage_event(connection, 5, "title", {"input": 25})
        connection.execute("UPDATE event SET data = ? WHERE seq = 5", (b"\xff",))
        _usage_event(connection, 6, "generate", {"input": 25})
        connection.execute(
            "UPDATE event SET type = 'session.usage.recorded.99' WHERE seq = 6"
        )
        _usage_event(connection, 7, "generate", {"input": 0})
        connection.execute("UPDATE event SET created = 0 WHERE seq = 7")
        _usage_event(connection, 8, "title", {"input": 25})
        connection.execute(
            "UPDATE event SET data = zeroblob(?) WHERE seq = 8",
            (MAX_PROVIDER_SQLITE_FIELD_BYTES + 1,),
        )
        _usage_event(connection, 9, "title", {"input": 1})
        connection.execute(
            "UPDATE event SET created = CAST(x'FF' AS TEXT) WHERE seq = 9"
        )

    snapshot = OpenCodeAdapter().collect([("machine", tmp_path)])
    assert snapshot.malformed_records == 4
    assert snapshot.conversations[0]["total_tokens"] == 189
    assert snapshot.conversations[0]["model_calls"] == 5
    assert [call["timestamp"] for call in snapshot.model_calls[-2:]] == [None, None]
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_channel_copies_keep_the_complete_conversation_and_stable_id(
    tmp_path: Path,
) -> None:
    stable = v2_database(tmp_path)
    beta = v2_database(tmp_path / "copy").rename(tmp_path / "opencode-beta.db")
    with closing(sqlite3.connect(beta)) as connection, connection:
        _usage_event(connection, 2, "title", {"input": 9})
    adapter = OpenCodeAdapter()
    snapshot = adapter.collect([("machine", tmp_path)])
    assert snapshot.duplicate_conversations == 1
    assert [row["id"] for row in snapshot.conversations] == ["opencode:ses_test"]
    assert snapshot.conversations[0]["total_tokens"] == 197
    stable.unlink()
    only_channel = adapter.collect([("machine", tmp_path)])
    assert only_channel.conversations == snapshot.conversations
    spec = resolve_adapter_spec("opencode")
    assert spec is not None
    assert diagnose_provider(spec, tmp_path).status == "compatible"


@pytest.mark.parametrize("failure", ["corrupt", "unsupported", "access"])
def test_bad_channel_preserves_readable_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    stable = v2_database(tmp_path)
    channel = tmp_path / "opencode-preview.db"
    if failure == "unsupported":
        with closing(sqlite3.connect(channel)) as connection, connection:
            connection.execute("CREATE TABLE session (id TEXT PRIMARY KEY)")
    else:
        channel.write_text(CANARY)
    if failure == "access":
        open_descriptor = _shared._open_provider_descriptor

        def open_readable_candidates(path: Path) -> int:
            if path == channel:
                raise PermissionError(CANARY)
            return open_descriptor(path)

        monkeypatch.setattr(
            _shared, "_open_provider_descriptor", open_readable_candidates
        )

    snapshot = OpenCodeAdapter().collect([("machine", tmp_path)])
    assert snapshot.conversations[0]["total_tokens"] == 188
    assert snapshot.malformed_records == 1
    assert CANARY not in json.dumps(snapshot.to_dict())
    spec = resolve_adapter_spec("opencode")
    assert spec is not None
    assert diagnose_provider(spec, tmp_path).status == "degraded"
    stable.unlink()
    expected = "unsupported-schema" if failure == "unsupported" else "degraded"
    assert diagnose_provider(spec, tmp_path).status == expected


def test_opencode_collection_converges_with_and_without_file_cache(
    tmp_path: Path,
) -> None:
    home = tmp_path / "provider"
    path = v2_database(home)
    args = ["collect", "--provider", "opencode", "--source", f"machine={home}"]
    regular = tmp_path / "regular.sqlite"
    full = tmp_path / "full.sqlite"
    runner = CliRunner()
    initial = runner.invoke(app, [*args, "--database", str(regular)])
    assert initial.exit_code == 0, initial.output
    with closing(sqlite3.connect(path)) as connection, connection:
        _usage_event(connection, 2, "generate", {"input": 12})
    for database_path, flags in ((regular, []), (regular, []), (full, ["--full"])):
        result = runner.invoke(app, [*args, "--database", str(database_path), *flags])
        assert result.exit_code == 0, result.output

    regular_engine = create_database_engine(regular)
    full_engine = create_database_engine(full)
    try:
        conversations = read_table(regular_engine, "conversations")
        assert conversations[0]["total_tokens"] == 200
        assert conversations[0]["normalization_version"] == 3
        for table in ("conversations", "turns", "model_calls"):
            assert read_table(regular_engine, table) == read_table(full_engine, table)
    finally:
        regular_engine.dispose()
        full_engine.dispose()


def test_collects_legacy_projection_usage_tools_turns_and_compactions(
    tmp_path: Path,
) -> None:
    home = tmp_path / "opencode"
    database(home)

    snapshot = OpenCodeAdapter().collect(
        [("laptop", home)], [("acme", "/srv/work/acme")]
    )

    conversation = snapshot.conversations[0]
    assert conversation["id"] == "opencode:ses_test"
    assert conversation["project"] == "acme"
    assert conversation["models"] == ["anthropic/claude-sonnet-4-6", "openai/gpt-5"]
    assert conversation["model_calls"] == 2
    assert conversation["tool_calls"] == 1
    assert conversation["input_tokens"] == 152
    assert conversation["uncached_input_tokens"] == 102
    assert conversation["cached_input_tokens"] == 40
    assert conversation["cache_write_input_tokens"] == 10
    assert conversation["output_tokens"] == 26
    assert conversation["reasoning_output_tokens"] == 6
    assert conversation["visible_output_tokens"] == 20
    assert conversation["total_tokens"] == 178
    assert [turn["status"] for turn in snapshot.turns] == ["completed", "aborted"]
    assert snapshot.tool_calls[0]["tool_name"] == "bash"
    assert snapshot.compaction_events[0]["turn_id"] == "opencode:ses_test:msg_user_1"
    assert CANARY not in str(snapshot.to_dict())


def test_collects_v2_with_split_and_inline_parts(tmp_path: Path) -> None:
    path = v2_database(tmp_path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE session_message SET time_created = 1777114800500 "
            "WHERE id = 'msg_user_2'"
        )
        connection.execute(
            "UPDATE session_message SET id = 'msg_user%3A1' WHERE id = 'msg_user_1'"
        )
        connection.execute(
            "UPDATE session_message SET data = ? WHERE id = 'msg_user_2'",
            (
                json.dumps(
                    {"text": CANARY, "content": [{"type": "tool", "name": "fake"}]}
                ),
            ),
        )
    connection.close()

    snapshot = OpenCodeAdapter().collect([("machine", tmp_path)])

    assert snapshot.malformed_records == 0
    assert snapshot.turns[0]["external_id"].startswith("opencode-escaped:")
    assert snapshot.turns[1]["external_id"] == "msg_user_2"
    assert {tool["tool_name"] for tool in snapshot.tool_calls} == {
        "shell",
        "patch",
        "subagent",
    }
    assert snapshot.turns[0]["tool_calls"] == 3
    assert snapshot.turns[1]["tool_calls"] == 0
    assert snapshot.conversations[0]["total_tokens"] == 188
    assert snapshot.turns[0]["total_tokens"] == 185
    assert snapshot.conversations[0]["model_calls"] == 3
    assert len(snapshot.compaction_events) == 1
    assert snapshot.model_calls[1]["total_tokens"] == 10
    assert snapshot.model_calls[1]["model"] == "anthropic/claude-sonnet-4-6"
    assert CANARY not in json.dumps(snapshot.to_dict())
    spec = resolve_adapter_spec("opencode")
    assert spec is not None
    assert diagnose_provider(spec, tmp_path).status == "compatible"


def test_v2_deduplicates_tool_call_ids_within_each_message(tmp_path: Path) -> None:
    path = v2_database(tmp_path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO session_part VALUES "
            "('msg_assistant_2', 'ses_test', 0, 'tool', 'call%3Ashell', "
            "1777114811500, 1777114812000, ?)",
            (json.dumps({"name": "shell", "state": {"input": CANARY}}),),
        )
    connection.close()

    snapshot = OpenCodeAdapter().collect([("machine", tmp_path)])
    assert snapshot.conversations[0]["tool_calls"] == 4
    assert [turn["tool_calls"] for turn in snapshot.turns] == [3, 1]
    assert [tool["tool_name"] for tool in snapshot.tool_calls].count("shell") == 2
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_collects_v2_before_split_parts_were_introduced(tmp_path: Path) -> None:
    path = v2_database(tmp_path)
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE session_part")
    connection.close()

    snapshot = OpenCodeAdapter().collect([("machine", tmp_path)])
    assert [tool["tool_name"] for tool in snapshot.tool_calls] == ["shell", "patch"]
    assert [tool["outcome"] for tool in snapshot.tool_calls] == ["completed", None]
    assert {tool["outcome_source"] for tool in snapshot.tool_calls} == {
        "sqlite-v2-inline"
    }


@pytest.mark.parametrize(
    ("key", "superseded"),
    [
        ("tokens", {"input": 1}),
        ("content", [{"type": "text", "text": CANARY}]),
        ("error", None),
        ("time", {"completed": 1_800_000_000_000}),
    ],
)
def test_v2_duplicate_message_keys_keep_last_metadata_value(
    tmp_path: Path, key: str, superseded: object
) -> None:
    path = v2_database(tmp_path)
    adapter = OpenCodeAdapter()
    with closing(sqlite3.connect(path)) as connection, connection:
        message = json.loads(
            connection.execute(
                "SELECT data FROM session_message WHERE id = 'msg_assistant_1'"
            ).fetchone()[0]
        )
        message["error"] = {"message": CANARY}
        encoded = json.dumps(message)
        connection.execute(
            "UPDATE session_message SET data = ? WHERE id = 'msg_assistant_1'",
            (encoded,),
        )
    expected = adapter.collect([("machine", tmp_path)])
    assert expected.conversations[0]["input_tokens"] == 159
    assert expected.turns[0]["status"] == "aborted"
    assert [row["tool_name"] for row in expected.tool_calls] == [
        "shell",
        "patch",
        "subagent",
    ]

    encoded = f"{{{json.dumps(key)}:{json.dumps(superseded)},{encoded[1:]}"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE session_message SET data = ? WHERE id = 'msg_assistant_1'",
            (encoded,),
        )
    actual = adapter.collect([("machine", tmp_path)]).to_dict()
    assert actual == expected.to_dict()
    assert CANARY not in json.dumps(actual)


def test_v2_duplicate_tool_times_use_existing_fallbacks(tmp_path: Path) -> None:
    path = v2_database(tmp_path)
    adapter = OpenCodeAdapter()
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TABLE session_part")
        connection.execute(
            "UPDATE session_message SET data = json_remove(data, '$.content[1].time') "
            "WHERE id = 'msg_assistant_1'"
        )
    expected = adapter.collect([("machine", tmp_path)]).to_dict()

    replacement = (
        '{"type":"tool","id":"call%3Ashell","name":"shell",'
        '"state":{"status":"completed"},'
        '"time":{"created":1777114801500,"created":1800000000000,'
        '"completed":1777114802000,"completed":1810000000000}}'
    )
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE session_message SET data = json_set(data, '$.content[1]', json(?)) "
            "WHERE id = 'msg_assistant_1'",
            (replacement,),
        )
    assert adapter.collect([("machine", tmp_path)]).to_dict() == expected


@pytest.mark.parametrize(
    "split_data",
    [
        {"name": "shell", "state": {"status": "error", "error": CANARY}},
        {"name": "shell", "state": {"status": "running"}},
        {"name": "shell", "state": {"status": {"label": CANARY}}},
        {"name": "shell", "state": {"status": "COMPLETED"}},
        {"name": "shell", "state": {"output": CANARY}, "status": "completed"},
        {"id": CANARY, "name": "shell", "state": {"status": "completed"}},
        {"name": "patch", "state": {"status": "completed"}},
        '{"name":"shell","state":{"status":"error","status":"completed"}}',
        "invalid JSON " + CANARY,
    ],
)
def test_v2_tool_outcomes_require_consistent_structured_evidence(
    tmp_path: Path, split_data: object
) -> None:
    path = v2_database(tmp_path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE session_part SET data = ? WHERE call_id = 'call%3Ashell'",
            (split_data if isinstance(split_data, str) else json.dumps(split_data),),
        )
    snapshot = OpenCodeAdapter().collect([("machine", tmp_path)])
    assert [(row["tool_name"], row["outcome"]) for row in snapshot.tool_calls] == [
        ("shell", "unknown"),
        ("patch", None),
        ("subagent", "failed"),
    ]
    assert CANARY not in json.dumps(snapshot.to_dict())


@pytest.mark.parametrize(
    "fields",
    [
        '"type":"tool","type":"text","id":"call%3Ashell"',
        '"type":"tool","id":"call%3Ashell","id":"privacy-canary-id"',
    ],
)
def test_v2_ambiguous_inline_keys_invalidate_matching_split_call(
    tmp_path: Path, fields: str
) -> None:
    path = v2_database(tmp_path)
    adapter = OpenCodeAdapter()
    before = adapter.collect([("machine", tmp_path)])
    prior_shell = next(
        tool for tool in before.tool_calls if tool["tool_name"] == "shell"
    )
    with closing(sqlite3.connect(path)) as connection, connection:
        # Preserve duplicate keys in the source JSON instead of parsing via dict.
        connection.execute(
            "UPDATE session_message SET data = ? WHERE id = 'msg_assistant_1'",
            (
                '{"content":[{'
                + fields
                + ',"name":"synthetic","time":{"created":1800000000000},'
                '"state":{"status":"error"}},'
                '{"type":"tool","type":"text","id":"unmatched","name":"synthetic",'
                '"time":{"completed":1810000000000}}]}',
            ),
        )
    snapshot = adapter.collect([("machine", tmp_path)])
    shell = [tool for tool in snapshot.tool_calls if tool["tool_name"] == "shell"]
    assert len(shell) == 1
    assert shell[0]["outcome"] == "unknown"
    assert shell[0]["outcome_source"] == "sqlite-v2-part"
    assert shell[0]["timestamp"] == prior_shell["timestamp"]
    assert len(snapshot.tool_calls) == 2
    assert snapshot.conversations[0]["ended_at"] == before.conversations[0]["ended_at"]
    assert "privacy-canary-id" not in repr(snapshot.tool_calls)


def _patch_status(path: Path, status: str) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE session_message "
            "SET data = json_set(data, '$.content[#-1].state.status', ?), "
            "time_updated = time_updated + ? "
            "WHERE id = 'msg_assistant_1'",
            (status, 0 if status == "running" else 100),
        )


def test_same_rank_opencode_copies_reconcile_terminal_evidence(tmp_path: Path) -> None:
    homes = [tmp_path / status for status in ("running", "completed", "error")]
    for home in homes:
        _patch_status(v2_database(home), home.name)
    adapter = OpenCodeAdapter()
    running, completed, failed = [
        adapter.collect([("machine", home)]) for home in homes
    ]
    assert (
        len(
            {
                snap.conversations[0]["content_hash"]
                for snap in (running, completed, failed)
            }
        )
        == 1
    )
    assert [
        next(
            call["outcome"]
            for call in adapter.collect(
                [("machine", home) for home in group]
            ).tool_calls
            if call["tool_name"] == "patch"
        )
        for group in (homes[:2], homes, list(reversed(homes)))
    ] == ["completed", "unknown", "unknown"]

    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        for snapshot, expected in (
            (running, None),
            (completed, "completed"),
            (failed, "unknown"),
            (completed, "unknown"),
        ):
            ingest_snapshot(engine, snapshot)
            rows = read_table(engine, "tool_calls")
            assert len(rows) == 3
            assert (
                next(row["outcome"] for row in rows if row["tool_name"] == "patch")
                == expected
            )
            if expected == "completed":
                metric = aggregate_insights(engine, InsightsQuery()).indicators[
                    "tool_outcomes"
                ]
                assert (metric["known"], metric["unknown"]) == (3, 0)
                assert "measured subset" not in metric["label"]
    finally:
        engine.dispose()


def test_reordered_same_name_tools_do_not_merge_unrelated_outcomes(
    tmp_path: Path,
) -> None:
    homes = [tmp_path / "first", tmp_path / "reordered"]
    tools = [
        {
            "type": "tool",
            "id": f"synthetic-{status}",
            "name": "patch",
            "state": {"status": status},
        }
        for status in ("completed", "error")
    ]
    for home, order in zip(homes, (tools, list(reversed(tools))), strict=True):
        path = v2_database(home)
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                "UPDATE session_message "
                "SET data = json_set(data, '$.content', json(?)) "
                "WHERE id = 'msg_assistant_1'",
                (json.dumps(order),),
            )
    adapter = OpenCodeAdapter()
    first, reordered = [adapter.collect([("machine", home)]) for home in homes]
    assert (
        first.conversations[0]["content_hash"]
        != reordered.conversations[0]["content_hash"]
    )
    combined = adapter.collect([("machine", home) for home in homes])
    assert sorted(
        row["outcome"] for row in combined.tool_calls if row["tool_name"] == "patch"
    ) == ["completed", "failed"]
    assert "synthetic-completed" not in repr(combined.to_dict())


def test_tool_outcomes_snapshot_schema_requires_qualified_evidence(
    tmp_path: Path,
) -> None:
    v2_database(tmp_path)
    payload = OpenCodeAdapter().collect([("machine", tmp_path)]).to_dict()
    assert Snapshot.from_dict(payload).tool_calls[0]["outcome"] == "completed"
    payload["schema_version"] = 7
    with pytest.raises(SnapshotValidationError, match="invalid_snapshot"):
        Snapshot.from_dict(payload)
    for row in payload["tool_calls"]:
        del row["outcome"]
        del row["outcome_source"]
    assert Snapshot.from_dict(payload).tool_calls[0]["outcome"] is None

    payload["schema_version"] = 8
    for invalid in (
        {"outcome": CANARY, "outcome_source": "sqlite-v2-both"},
        {"outcome": "failed", "outcome_source": "sqlite-v1"},
        {"outcome": "completed", "outcome_source": CANARY},
        {"outcome": "failed", "outcome_source": None},
    ):
        payload["tool_calls"][0].update(invalid)
        with pytest.raises(SnapshotValidationError, match="invalid_snapshot"):
            Snapshot.from_dict(payload)


def test_tool_outcomes_reingestion_report_export_and_retention(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    home = tmp_path / "source"
    v2_database(home)
    legacy_home = tmp_path / "legacy"
    database(legacy_home)
    usage = tmp_path / "usage.sqlite"
    engine = create_database_engine(usage)
    runner = CliRunner()
    args = ["collect", "--provider", "opencode", "--source", f"machine={home}"]
    report_args = ["report", "insights", "--database", str(usage)]
    safe_query = {
        "version": 1,
        "profile": "share-safe",
        "window": {"since": None, "until": None},
        "filters": {},
    }
    detailed_query = {**safe_query, "profile": "detailed"}
    reader = "reader"
    writer = "writer"
    headers = {"Authorization": f"Bearer {reader}"}
    route = "/api/v1/reporting/tool-outcomes"
    try:
        legacy = OpenCodeAdapter().collect([("machine", legacy_home)])
        assert all(row["outcome"] is None for row in legacy.tool_calls)
        assert {row["outcome_source"] for row in legacy.tool_calls} == {"sqlite-v1"}
        legacy_payload = legacy.to_dict()
        legacy_payload["schema_version"] = 7
        for row in legacy_payload["tool_calls"]:
            del row["outcome"]
            del row["outcome_source"]
        ingest_snapshot(engine, Snapshot.from_dict(legacy_payload))
        before = runner.invoke(app, report_args)
        assert before.exit_code == 0, before.output
        assert "n/a (0 of 0 known outcomes)" in before.output
        assert "measured subset" not in before.output

        for _ in range(2):
            result = runner.invoke(app, [*args, "--database", str(usage)])
            assert result.exit_code == 0, result.output
            assert CANARY not in result.output
        rows = read_table(engine, "tool_calls")
        assert sorted(
            (row["outcome"] or "", row["outcome_source"]) for row in rows
        ) == [
            ("", "sqlite-v2-inline"),
            ("completed", "sqlite-v2-both"),
            ("failed", "sqlite-v2-part"),
        ]
        assert "call%3Ashell" not in repr(rows)
        assert CANARY not in repr(rows)
        [transfer] = extract_snapshots(usage)
        assert sorted(row["outcome"] or "" for row in transfer.tool_calls) == [
            "",
            "completed",
            "failed",
        ]
        assert CANARY not in json.dumps(transfer.to_dict())
        assert "call%3Ashell" not in json.dumps(transfer.to_dict())

        detailed = runner.invoke(app, [*report_args, "--json"])
        assert detailed.exit_code == 0, detailed.output
        metric = json.loads(detailed.output)["indicators"]["tool_outcomes"]
        assert (
            metric["failed"],
            metric["known"],
            metric["unknown"],
            metric["rate"],
        ) == (1, 2, 1, 0.5)
        assert "quality or productivity" in metric["label"]
        assert "measured subset" in metric["label"]
        terminal = runner.invoke(app, report_args)
        assert terminal.exit_code == 0, terminal.output
        assert "measured subset" in terminal.output
        safe = runner.invoke(app, [*report_args, "--share-safe", "--json"])
        assert safe.exit_code == 0, safe.output
        assert "tool_outcomes" not in safe.output

        with TestClient(create_app(engine)) as client:
            assert client.post(route, json=detailed_query).status_code == 401

        with TestClient(
            create_app(engine, api_token=writer, read_token=reader)
        ) as client:
            assert client.post(route, json=detailed_query).status_code == 401
            denied = {"Authorization": f"Bearer {writer}"}
            assert (
                client.post(route, json=detailed_query, headers=denied).status_code
                == 403
            )
            response = client.post(route, json=detailed_query, headers=headers)
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == {"tool_outcomes": metric}
            assert CANARY not in response.text
            assert "call%3Ashell" not in response.text
            assert client.post(route, json=safe_query, headers=headers).json() == {}
            for query in (detailed_query, safe_query):
                dashboard = client.post(
                    "/api/v1/reporting/dashboard", json=query, headers=headers
                )
                assert dashboard.status_code == 200
                assert "toolOutcomes" not in dashboard.text
                assert "outcome_source" not in dashboard.text
                assert CANARY not in dashboard.text

        export_csv(engine, tmp_path / "exports")
        for profile in (False, True):
            html = tmp_path / f"dashboard-{profile}.html"
            generate_dashboard(engine, html, share_safe=profile)
            contents = html.read_text()
            assert CANARY not in contents
            assert "toolOutcomes" not in contents
            assert "sqlite-v2-both" not in contents
        csv_text = (tmp_path / "exports" / "tool_calls.csv").read_text()
        assert "outcome" not in csv_text
        assert CANARY not in csv_text
        assert CANARY not in caplog.text

        retain_before(engine, datetime(2027, 1, 1, tzinfo=UTC), apply=True)
        assert read_table(engine, "tool_calls") == []
        empty = runner.invoke(app, report_args)
        assert empty.exit_code == 0, empty.output
        assert "n/a (0 of 0 known outcomes)" in empty.output
    finally:
        engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
@pytest.mark.parametrize("unversioned", [False, True])
def test_tool_outcome_migration_preserves_invocations(
    tmp_path: Path, backend: str, unversioned: bool
) -> None:
    v2_database(tmp_path)
    snapshot = OpenCodeAdapter().collect([("machine", tmp_path)])
    sqlite_engine = (
        create_database_engine(tmp_path / "usage.sqlite")
        if backend == "sqlite"
        else None
    )
    try:
        with (
            nullcontext(sqlite_engine)
            if sqlite_engine
            else postgresql_engine() as engine
        ):
            ingest_snapshot(engine, snapshot)
            metric = aggregate_insights(engine, InsightsQuery()).indicators[
                "tool_outcomes"
            ]
            assert (metric["failed"], metric["known"], metric["unknown"]) == (1, 2, 1)
            before = read_table(engine, "tool_calls")
            downgrade_database(engine, "0016")
            assert {"outcome", "outcome_source"}.isdisjoint(
                column["name"] for column in inspect(engine).get_columns("tool_calls")
            )
            if unversioned:
                with engine.begin() as connection:
                    connection.execute(text("DROP TABLE alembic_version"))
            upgrade_database(engine)
            assert read_table(engine, "tool_calls") == [
                {**row, "outcome": None, "outcome_source": None} for row in before
            ]
            ingest_snapshot(engine, snapshot)
            assert read_table(engine, "tool_calls") == before
    finally:
        if sqlite_engine is not None:
            sqlite_engine.dispose()


@pytest.mark.parametrize(("status", "usage"), [("failed", 6), ("running", 0)])
def test_v2_counts_compaction_usage_only_after_settlement(
    tmp_path: Path, status: str, usage: int
) -> None:
    path = v2_database(tmp_path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE session_message SET data = ? WHERE id = 'msg_compaction'",
            (json.dumps({"status": status, "tokens": {"input": 6}}),),
        )
    connection.close()

    snapshot = OpenCodeAdapter().collect([("machine", tmp_path)])
    assert snapshot.conversations[0]["total_tokens"] == 178 + usage
    assert len(snapshot.compaction_events) == 1


@pytest.mark.parametrize("oversized_table", [None, "message", "part"])
def test_upgrade_prefers_v2_and_keeps_unmigrated_sessions(
    tmp_path: Path, oversized_table: str | None
) -> None:
    home = tmp_path / "upgraded"
    path = v2_database(home)
    legacy = current_database(tmp_path / "legacy")
    with sqlite3.connect(path) as connection:
        connection.execute("ATTACH DATABASE ? AS legacy", (str(legacy),))
        connection.executescript(
            """
            CREATE TABLE session AS SELECT * FROM legacy.session;
            CREATE TABLE message AS SELECT * FROM legacy.message;
            CREATE TABLE part AS SELECT * FROM legacy.part;
            INSERT INTO session
              SELECT 'ses_test', directory, time_created, time_updated FROM session;
            INSERT INTO message
              VALUES ('msg_frozen', 'ses_test', 1777114812000, 1777114812000,
                      '{"role":"assistant","tokens":{"input":999}}');
            """
        )
        if oversized_table == "message":
            connection.execute(
                "UPDATE message SET data = zeroblob(?) WHERE id = 'msg_frozen'",
                (MAX_PROVIDER_SQLITE_FIELD_BYTES + 1,),
            )
        elif oversized_table == "part":
            connection.execute(
                "INSERT INTO part VALUES ('prt_frozen', 'msg_frozen', 'ses_test', "
                "1777114812000, 1777114812000, zeroblob(?))",
                (MAX_PROVIDER_SQLITE_FIELD_BYTES + 1,),
            )
    connection.close()

    snapshot = OpenCodeAdapter().collect([("machine", home)])

    assert {row["id"]: row["total_tokens"] for row in snapshot.conversations} == {
        "opencode:ses_current": 183,
        "opencode:ses_test": 188,
    }
    assert snapshot.malformed_records == 0
    assert len(snapshot.model_calls) == 5


def test_upgrade_rejects_oversized_row_in_unmigrated_session(tmp_path: Path) -> None:
    home = tmp_path / "upgraded"
    path = v2_database(home)
    legacy = current_database(tmp_path / "legacy")
    with sqlite3.connect(path) as connection:
        connection.execute("ATTACH DATABASE ? AS legacy", (str(legacy),))
        connection.executescript(
            """
            CREATE TABLE session AS SELECT * FROM legacy.session;
            CREATE TABLE message AS SELECT * FROM legacy.message;
            CREATE TABLE part AS SELECT * FROM legacy.part;
            """
        )
        connection.execute(
            "UPDATE message SET data = zeroblob(?) WHERE id = 'msg_user_1'",
            (MAX_PROVIDER_SQLITE_FIELD_BYTES + 1,),
        )
    connection.close()

    with pytest.raises(ProviderDataLimitError, match="field_too_large"):
        OpenCodeAdapter().collect([("machine", home)])


def add_v1_recovery_tables(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE session AS SELECT * FROM session_v2;
        CREATE TABLE message (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL, time_created INTEGER,
            time_updated INTEGER, data TEXT NOT NULL
        );
        """
    )


@pytest.mark.parametrize(
    "case",
    [
        "first-attempt",
        "retry",
        "empty-counters",
        "invalid-counters",
        "zero-cache-counter",
        "preserve-model",
    ],
)
def test_upgrade_recovers_paired_v1_compaction_usage_once(
    tmp_path: Path, case: str
) -> None:
    path = v2_database(tmp_path)
    with sqlite3.connect(path) as connection:
        add_v1_recovery_tables(connection)
        connection.execute(
            "UPDATE session_message SET data = ? WHERE id = 'msg_compaction'",
            (
                json.dumps(
                    {
                        "status": "completed",
                        "summary": CANARY,
                        "model": {"providerID": "v2-provider", "id": "v2-model"},
                    }
                ),
            ),
        )
        summary = {
            "role": "assistant",
            "summary": True,
            "parentID": "msg_compaction",
            "providerID": "openai",
            "modelID": "gpt-5",
            "time": {"created": 1_777_114_803_500, "completed": 1_777_114_804_000},
            "tokens": {"input": 7, "output": 3},
            "text": CANARY,
        }
        if case == "preserve-model":
            del summary["modelID"]
        unrelated = {**summary, "parentID": "msg_user_1", "tokens": {"input": 999}}
        attempts = [
            ("msg_other", 1_777_114_802_000, unrelated),
            ("msg_summary", 1_777_114_803_500, summary),
        ]
        if case == "retry":
            attempts.append(
                (
                    "msg_failed",
                    1_777_114_803_000,
                    {**summary, "error": {"message": CANARY}},
                )
            )
        elif case in {"empty-counters", "invalid-counters", "zero-cache-counter"}:
            counters: dict[str, Any] = {
                "empty-counters": {},
                "invalid-counters": {"input": True, "cache": {"read": "0"}},
                "zero-cache-counter": {"cache": {"read": 0}},
            }
            attempts.append(
                (
                    "msg_earlier_summary",
                    1_777_114_803_000,
                    {**summary, "tokens": counters[case]},
                )
            )
        connection.executemany(
            "INSERT INTO message VALUES (?, 'ses_test', ?, 1777114804000, ?)",
            [
                (message_id, time_created, json.dumps(data))
                for message_id, time_created, data in attempts
            ],
        )
    connection.close()

    snapshot = OpenCodeAdapter().collect([("machine", tmp_path)])
    recovered_tokens = 0 if case == "zero-cache-counter" else 10
    assert snapshot.conversations[0]["total_tokens"] == 178 + recovered_tokens
    assert [call["total_tokens"] for call in snapshot.model_calls] == [
        175,
        recovered_tokens,
        3,
    ]
    assert snapshot.model_calls[1]["model"] == (
        "v2-provider/v2-model" if case == "preserve-model" else "openai/gpt-5"
    )
    assert len(snapshot.compaction_events) == 1
    assert snapshot.malformed_records == 0
    assert CANARY not in json.dumps(snapshot.to_dict())


@pytest.mark.parametrize(
    ("pending", "legacy_session"),
    [(False, "ses_test"), (True, "ses_other"), (True, "ses_test")],
)
def test_v2_ignores_oversized_unrelated_v1_message(
    tmp_path: Path, pending: bool, legacy_session: str
) -> None:
    path = v2_database(tmp_path)
    with sqlite3.connect(path) as connection:
        add_v1_recovery_tables(connection)
        if pending:
            connection.execute(
                "UPDATE session_message SET data = ? WHERE id = 'msg_compaction'",
                (json.dumps({"status": "completed", "summary": CANARY}),),
            )
            connection.execute(
                "INSERT INTO message VALUES ('msg_summary', 'ses_test', 1, 1, ?)",
                (
                    json.dumps(
                        {
                            "role": "assistant",
                            "summary": True,
                            "parentID": "msg_compaction",
                            "time": {"completed": 1_777_114_804_000},
                            "tokens": {"input": 7, "output": 3},
                            "text": CANARY,
                        }
                    ),
                ),
            )
        connection.execute(
            "INSERT INTO message VALUES ('msg_unused', ?, 0, 0, zeroblob(?))",
            (legacy_session, MAX_PROVIDER_SQLITE_FIELD_BYTES + 1),
        )
    connection.close()

    snapshot = OpenCodeAdapter().collect([("machine", tmp_path)])
    assert snapshot.conversations[0]["total_tokens"] == 188
    assert snapshot.malformed_records == 0
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_v2_forks_skip_copied_history_and_children_keep_their_own_usage(
    tmp_path: Path,
) -> None:
    path = v2_database(tmp_path)
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            INSERT INTO session_v2
              SELECT 'ses_fork', directory, title, metadata, 1777114810000,
                     time_updated, NULL, id
              FROM session_v2 WHERE id = 'ses_test';
            INSERT INTO session_message
              SELECT id || '_fork', 'ses_fork', type, seq, time_created,
                     time_updated, data
              FROM session_message WHERE session_id = 'ses_test';
            INSERT INTO session_part
              SELECT message_id || '_fork', 'ses_fork', ordinal, type, call_id,
                     time_created, time_updated, data FROM session_part;
            INSERT INTO session_v2
              SELECT 'ses_child', directory, title, metadata, time_created,
                     time_updated, id, NULL
              FROM session_v2 WHERE id = 'ses_test';
            INSERT INTO session_message
              VALUES ('msg_child', 'ses_child', 'assistant', 1, 1777114802000,
                      1777114803000, '{"tokens":{"input":4}}');
            """
        )
    connection.close()

    snapshot = OpenCodeAdapter().collect([("machine", tmp_path)])

    assert {
        row["id"]: (row["total_tokens"], row["tool_calls"], row["event_count"])
        for row in snapshot.conversations
    } == {
        "opencode:ses_child": (4, 0, 1),
        "opencode:ses_fork": (3, 0, 2),
        "opencode:ses_test": (188, 3, 5),
    }
    assert snapshot.malformed_records == 0
    assert len(snapshot.compaction_events) == 1


def test_v2_skips_malformed_message_and_part_data(tmp_path: Path) -> None:
    path = v2_database(tmp_path)
    invalid = [CANARY, json.dumps([CANARY]), b"\xff", "[" * 2_000 + CANARY]
    with sqlite3.connect(path) as connection:
        for sequence, data in enumerate(invalid, 10):
            connection.execute(
                "INSERT INTO session_message VALUES "
                "(?, 'ses_test', 'assistant', ?, 1777114802000, 1777114802000, ?)",
                (f"msg_invalid_{sequence}", sequence, data),
            )
            connection.execute(
                "INSERT INTO session_part VALUES "
                "('msg_assistant_1', 'ses_test', ?, 'tool', NULL, "
                "1777114802000, 1777114802000, ?)",
                (sequence, data),
            )
    connection.close()

    snapshot = OpenCodeAdapter().collect([("machine", tmp_path)])

    assert snapshot.malformed_records == 2 * len(invalid)
    assert snapshot.conversations[0]["total_tokens"] == 188
    assert len(snapshot.tool_calls) == 3
    assert CANARY not in json.dumps(snapshot.to_dict())
    spec = resolve_adapter_spec("opencode")
    assert spec is not None
    assert diagnose_provider(spec, tmp_path).status == "degraded"


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("session_v2", "time_updated"),
        ("session_message", "seq"),
        ("session_part", "data"),
    ],
)
def test_v2_reports_missing_required_columns(
    tmp_path: Path, table: str, column: str
) -> None:
    path = v2_database(tmp_path)
    with sqlite3.connect(path) as connection:
        connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    connection.close()

    spec = resolve_adapter_spec("opencode")
    assert spec is not None
    assert diagnose_provider(spec, tmp_path).status == "unsupported-schema"


def test_collects_opencode_1_18_23_message_and_part_schema(tmp_path: Path) -> None:
    home = tmp_path / "opencode"
    current_database(home)

    snapshot = OpenCodeAdapter().collect(
        [("laptop", home)], [("acme", "/srv/work/acme")]
    )

    conversation = snapshot.conversations[0]
    assert conversation["id"] == "opencode:ses_current"
    assert conversation["project"] == "acme"
    assert conversation["models"] == ["anthropic/claude-sonnet-4-6", "openai/gpt-5"]
    assert conversation["model_calls"] == 2
    assert conversation["tool_calls"] == 1
    assert conversation["input_tokens"] == 152
    assert conversation["uncached_input_tokens"] == 102
    assert conversation["cached_input_tokens"] == 40
    assert conversation["cache_write_input_tokens"] == 10
    assert conversation["output_tokens"] == 26
    assert conversation["reasoning_output_tokens"] == 6
    assert conversation["visible_output_tokens"] == 20
    assert conversation["unattributed_tokens"] == 5
    assert conversation["total_tokens"] == 183
    assert snapshot.tool_calls[0]["tool_name"] == "bash"
    assert snapshot.compaction_events[0]["turn_id"] == "opencode:ses_current:msg_user_2"
    assert CANARY not in str(snapshot.to_dict())


def test_current_schema_skips_malformed_parts_without_exposing_them(
    tmp_path: Path,
) -> None:
    home = tmp_path / "opencode"
    current_database(home, malformed=True)

    snapshot = OpenCodeAdapter().collect([("machine", home)])

    assert snapshot.malformed_records == 1
    assert snapshot.conversations[0]["tool_calls"] == 1
    assert CANARY not in str(snapshot.to_dict())
    spec = resolve_adapter_spec("opencode")
    assert spec is not None
    assert diagnose_provider(spec, home).status == "degraded"


def test_deduplicates_copies_and_handles_partial_or_malformed_rows(
    tmp_path: Path,
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    database(first, malformed=True)
    database(second, extra=True)

    snapshot = OpenCodeAdapter().collect([("desktop", first), ("laptop", second)])

    assert snapshot.duplicate_conversations == 1
    assert snapshot.malformed_records == 1
    assert snapshot.conversations[0]["source_machine"] == "laptop"
    assert snapshot.conversations[0]["event_count"] == 6
    assert (
        snapshot.to_dict()
        == OpenCodeAdapter().collect([("desktop", first), ("laptop", second)]).to_dict()
    )

    with pytest.raises(ValueError, match="Missing OpenCode database"):
        OpenCodeAdapter().collect([("machine", tmp_path / "missing")])


def test_rejects_old_schema_without_exposing_records(tmp_path: Path) -> None:
    home = tmp_path / "old"
    home.mkdir()
    connection = sqlite3.connect(home / "opencode.db")
    connection.execute("CREATE TABLE session (id TEXT PRIMARY KEY)")
    connection.commit()
    connection.close()

    with pytest.raises(
        ValueError, match="Unsupported OpenCode database schema"
    ) as error:
        OpenCodeAdapter().collect([("machine", home)])
    assert CANARY not in str(error.value)
    spec = resolve_adapter_spec("opencode")
    assert spec is not None
    assert diagnose_provider(spec, home).status == "unsupported-schema"


def test_rejects_timezone_naive_timestamps() -> None:
    assert _timestamp("2026-08-25T10:00:00") is None


def test_rejects_incomplete_current_schema_instead_of_using_projection(
    tmp_path: Path,
) -> None:
    home = tmp_path / "incomplete"
    database(home)
    connection = sqlite3.connect(home / "opencode.db")
    connection.execute("CREATE TABLE message (id TEXT PRIMARY KEY, data TEXT)")
    connection.commit()
    connection.close()

    with pytest.raises(
        ValueError, match="Unsupported OpenCode database schema"
    ) as error:
        OpenCodeAdapter().collect([("machine", home)])
    assert CANARY not in str(error.value)
    spec = resolve_adapter_spec("opencode")
    assert spec is not None
    assert diagnose_provider(spec, home).status == "unsupported-schema"


@pytest.mark.parametrize("build", [database, current_database, v2_database])
def test_privacy_canary_is_absent_from_storage_and_exports(
    tmp_path: Path, build: Callable[[Path], Path]
) -> None:
    home = tmp_path / "opencode"
    path = build(home)
    if build is v2_database:
        with closing(sqlite3.connect(path)) as connection, connection:
            _usage_event(connection, 2, "generate", {"input": 12})
    snapshot = OpenCodeAdapter().collect([("machine", home)])
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        ingest_snapshot(engine, snapshot)
        recollected = OpenCodeAdapter().collect([("machine", home)])
        assert recollected.to_dict() == snapshot.to_dict()
        assert ingest_snapshot(engine, recollected).written == 0
        rows = {name: read_table(engine, name) for name in TABLES}
        assert CANARY not in json.dumps(rows)
        output = tmp_path / "reports"
        paths = export_csv(engine, output)
        dashboard = output / "dashboard.html"
        generate_dashboard(engine, dashboard)
        assert all(CANARY not in path.read_text() for path in paths)
        assert CANARY not in dashboard.read_text()
    finally:
        engine.dispose()
