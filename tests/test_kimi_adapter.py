from __future__ import annotations

import json
import shutil
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from storage_helpers import read_table
from typer.testing import CliRunner

from cli_consumption.adapters.base import UnsupportedProviderFormat
from cli_consumption.adapters.kimi import KimiAdapter
from cli_consumption.cli import app
from cli_consumption.dashboard import generate_dashboard
from cli_consumption.exporting import export_csv
from cli_consumption.storage import TABLES, create_database_engine, ingest_snapshot

CANARY = "SECRET_CANARY_kimi_do_not_export"


def _fixture(home: Path) -> None:
    wire = home / "sessions" / "work-key" / "kimi-1" / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    records = [
        {"type": "metadata", "protocol_version": "1.10"},
        {
            "timestamp": 1787824800.0,
            "message": {"type": "TurnBegin", "payload": {"user_input": CANARY}},
        },
        {
            "timestamp": 1787824800.5,
            "message": {
                "type": "StatusUpdate",
                "payload": {
                    "token_usage": {
                        "input_other": 10,
                        "input_cache_read": 3,
                        "input_cache_creation": 2,
                        "output": 4,
                    },
                    "context_tokens": 15,
                    "max_context_tokens": 128000,
                    "message_id": "model-1",
                },
            },
        },
        {
            "timestamp": 1787824801.0,
            "message": {
                "type": "ToolCall",
                "payload": {
                    "id": "tool-1",
                    "function": {"name": "Shell", "arguments": CANARY},
                },
            },
        },
        {
            "timestamp": 1787824801.5,
            "message": {"type": "CompactionEnd", "payload": {}},
        },
        {"timestamp": 1787824802.0, "message": {"type": "TurnEnd", "payload": {}}},
    ]
    wire.write_text(
        "\n".join(json.dumps(record) for record in records) + "\nnot-json\n",
        encoding="utf-8",
    )


def test_collects_kimi_wire_metadata_and_discards_content(tmp_path: Path) -> None:
    home = tmp_path / "kimi"
    _fixture(home)
    snapshot = KimiAdapter().collect([("desktop", home)])

    assert snapshot.conversations[0]["input_tokens"] == 15
    assert snapshot.conversations[0]["output_tokens"] == 4
    assert snapshot.tool_calls[0]["tool_name"] == "Shell"
    assert len(snapshot.context_samples) == 1
    assert len(snapshot.compaction_events) == 1
    assert snapshot.malformed_records == 1
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_kimi_deduplicates_and_rejects_missing_source(tmp_path: Path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    _fixture(first)
    _fixture(second)
    snapshot = KimiAdapter().collect([("a", first), ("b", second)])
    assert snapshot.duplicate_conversations == 1
    with pytest.raises(ValueError, match="Missing Kimi"):
        KimiAdapter().collect([("x", tmp_path / "missing")])


def _usage(scope: str, time: int = 1795098853000) -> dict:
    return {
        "type": "usage.record",
        "time": time,
        "usageScope": scope,
        "model": "kimi-k3",
        "usage": {
            "inputOther": 10,
            "inputCacheRead": 3,
            "inputCacheCreation": 2,
            "output": 4,
            "raw": CANARY,
        },
    }


def _write_code_wire(
    session: Path, agent: str, *records: object, version: str = "1.5"
) -> Path:
    wire = session / "agents" / agent / "wire.jsonl"
    wire.parent.mkdir(parents=True, exist_ok=True)
    metadata = {"type": "metadata", "protocol_version": version}
    wire.write_text(
        "".join(json.dumps(value) + "\n" for value in (metadata, *records)),
        encoding="utf-8",
    )
    return wire


def _code_fixture(home: Path, custom: dict | None = None) -> Path:
    # Deliberately use the same session ID as in the legacy fixture.
    session = home / "sessions" / "work-key" / "session_kimi-1"
    session.mkdir(parents=True)
    (session / "state.json").write_text(
        json.dumps(
            {
                "id": "kimi-1",
                "version": 2,
                "cwd": f"/work/{CANARY}",
                "title": CANARY,
                "custom": custom or {},
                "agents": {
                    "main": {"type": "main", "homedir": f"/private/{CANARY}"},
                    "worker": {"type": "sub", "labels": {"parentAgentId": "main"}},
                },
            }
        ),
        encoding="utf-8",
    )
    start = 1795098852000
    _write_code_wire(
        session,
        "main",
        {"type": "turn.prompt", "time": start, "turnId": 0, "input": CANARY},
        {
            "type": "context.append_loop_event",
            "time": start + 500,
            "event": {"type": "tool.call", "name": "read_file", "arguments": CANARY},
        },
        _usage("turn", start + 1000),
        {
            "type": "context.append_loop_event",
            "time": start + 1000,
            "event": {
                "type": "step.end",
                "llmFirstTokenLatencyMs": 650,
                "usage": _usage("turn")["usage"],
            },
        },
        {"type": "full_compaction.complete", "time": start + 1500},
        {
            "type": "turn.ended",
            "time": start + 2000,
            "turnId": 0,
            "reason": "completed",
            "durationMs": 1950,
        },
        {"type": "turn.prompt", "time": start + 2100, "turnId": 1, "input": CANARY},
        _usage("turn", start + 2200),
        _usage("session", start + 2300),
        _usage("prediction", start + 2400),
        _usage("unknown", start + 2450),
        {
            "type": "turn.ended",
            "time": start + 2500,
            "turnId": 1,
            "reason": "cancelled",
            "error": CANARY,
        },
    )
    _write_code_wire(
        session,
        "worker",
        {"type": "turn.prompt", "time": start + 250, "turnId": 0, "input": CANARY},
        _usage("turn", start + 500),
        {"type": "turn.ended", "time": start + 750, "turnId": 0, "reason": "completed"},
    )
    return session


def test_collects_kimi_code_calls_once_and_links_separate_agent_usage(
    tmp_path: Path,
) -> None:
    _code_fixture(tmp_path)
    snapshot = KimiAdapter().collect([("desktop", tmp_path)], [("demo", "/work")])

    main, worker = snapshot.conversations
    assert (main["id"], worker["id"]) == (
        "kimi:code:kimi-1",
        "kimi:code:kimi-1:agent:worker",
    )
    assert main["project"] == worker["project"] == "demo"
    assert (main["model_calls"], worker["model_calls"]) == (4, 1)
    assert (main["total_tokens"], worker["total_tokens"]) == (76, 19)
    assert main["models"] == ["kimi-k3"]
    assert snapshot.malformed_records == 0
    first, second, child = snapshot.turns
    assert first["duration_ms"] == 1950
    assert first["time_to_first_token_ms"] == 650
    assert first["model_calls"] == second["model_calls"] == child["model_calls"] == 1
    assert first["cached_input_tokens"] == 3
    assert first["cache_write_input_tokens"] == 2
    assert second["status"] == "aborted"
    assert [row["turn_id"] for row in snapshot.model_calls] == [
        first["id"],
        second["id"],
        None,
        None,
        child["id"],
    ]
    assert snapshot.tool_calls[0]["tool_name"] == "read_file"
    assert len(snapshot.compaction_events) == 1
    edge = snapshot.subagents[0]
    assert edge["parent_thread_id"] == main["external_id"]
    assert edge["child_thread_id"] == worker["external_id"]
    assert edge["tokens_used"] == 19
    assert edge["status"] == "completed"
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_kimi_code_wire_1_2_coexists_with_wire_1_5_and_legacy(tmp_path: Path) -> None:
    modern, legacy = tmp_path / ".kimi-code", tmp_path / ".kimi"
    session = _code_fixture(modern)
    _write_code_wire(session, "worker", _usage("session"), version="1.2")
    _fixture(legacy)

    snapshot = KimiAdapter().collect([("desktop", modern), ("desktop", legacy)])
    rows = {row["external_id"]: row for row in snapshot.conversations}
    old = rows["kimi-1"]
    main, worker = rows["code:kimi-1"], rows["code:kimi-1:agent:worker"]
    assert old["total_tokens"] == 19
    assert (main["source"], main["total_tokens"]) == ("wire-jsonl-1.5", 76)
    assert (worker["source"], worker["total_tokens"]) == ("wire-jsonl-1.2", 19)
    assert snapshot.malformed_records == 1  # The legacy fixture has one malformed line.


def test_kimi_code_counts_usage_without_scope_at_conversation_level(
    tmp_path: Path,
) -> None:
    session = _code_fixture(tmp_path)
    usage = _usage("session")
    del usage["usageScope"]
    _write_code_wire(
        session,
        "main",
        {"type": "turn.prompt", "time": 1795098852000, "turnId": 0},
        usage,
        {**usage, "usageScope": None},
        {**usage, "usageScope": "unknown"},
    )

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    main = snapshot.conversations[0]
    assert (main["model_calls"], main["total_tokens"]) == (2, 38)
    assert (snapshot.turns[0]["model_calls"], snapshot.turns[0]["total_tokens"]) == (
        0,
        0,
    )
    assert [
        row["turn_id"]
        for row in snapshot.model_calls
        if row["conversation_id"] == main["id"]
    ] == [None, None]
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_kimi_code_conversation_ids_reserve_code_namespace(tmp_path: Path) -> None:
    _fixture(tmp_path)
    _code_fixture(tmp_path)
    legacy = tmp_path / "sessions" / "work-key" / "kimi-1"
    legacy.rename(legacy.with_name("code:kimi-1"))

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    assert [row["id"] for row in snapshot.conversations] == [
        "kimi:code:kimi-1",
        "kimi:code:kimi-1:agent:worker",
    ]


def test_kimi_code_new_prompt_aborts_unfinished_turn(tmp_path: Path) -> None:
    session = _code_fixture(tmp_path)
    start = 1795098852000
    _write_code_wire(
        session,
        "main",
        {"type": "turn.prompt", "time": start, "turnId": 0},
        {"type": "turn.prompt", "time": start + 1000, "turnId": 1},
    )

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    first, second = snapshot.turns[:2]
    assert first["status"] == "aborted"
    assert first["ended_at"] == second["started_at"]
    assert first["duration_ms"] == 1000
    assert second["status"] == "in-progress"


IMPORTED_AT = 1795098000000  # Time the import writer stamps on every record.
RESUMED_AT = 1795098852000  # Kimi Code appends after the import, at wall time.


def _imported_records(agent: str) -> list[dict]:
    """Records an upstream import writer produces (Kimi Code 2.9.0).

    ``buildTurnRecords`` writes prompts without ``turnId``, messages without time,
    and then ``turn.ended``; ``writeMainAgentWire`` adds subagent task records, the
    last token count, and the todo store. Imports never write usage records.
    """
    message = {"role": "user", "content": [{"type": "text", "text": CANARY}]}
    tool_call = {"type": "function", "id": "call-1", "name": "Shell"}
    return [
        {
            "type": "turn.prompt",
            "agentId": agent,
            "input": message["content"],
            "origin": {"kind": "user"},
            "time": IMPORTED_AT,
        },
        {"type": "context.append_message", "message": message},
        {
            "type": "context.append_message",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": CANARY}],
                "toolCalls": [{**tool_call, "arguments": CANARY}],
            },
        },
        {
            "type": "turn.ended",
            "agentId": agent,
            "turnId": 0,
            "reason": "completed",
            "time": IMPORTED_AT,
        },
        {
            "type": "turn.prompt",
            "agentId": agent,
            "input": [],
            "origin": {"kind": "system_trigger", "name": "imported_orphan"},
            "time": IMPORTED_AT,
        },
        {
            "type": "context.append_message",
            "message": {"role": "assistant", "content": [], "toolCalls": []},
        },
        {
            "type": "turn.ended",
            "agentId": agent,
            "turnId": 1,
            "reason": "completed",
            "time": IMPORTED_AT,
        },
        {
            "type": "task.started",
            "agentId": "main",
            "info": {"description": CANARY},
            "time": IMPORTED_AT,
        },
        {
            "type": "task.terminated",
            "agentId": "main",
            "info": {"description": CANARY},
            "time": IMPORTED_AT,
        },
        {
            "type": "token_counting.measured",
            "agentId": agent,
            "length": 3,
            "tokens": 90000,
            "time": IMPORTED_AT,
        },
        {
            "type": "tools.update_store",
            "agentId": agent,
            "key": "todo",
            "value": [{"title": CANARY}],
            "time": IMPORTED_AT,
        },
    ]


def _resumed_records(agent: str) -> list[dict]:
    """Records Kimi Code appends when the imported session is resumed."""
    start = RESUMED_AT
    return [
        {"type": "tools.settled", "agentId": agent, "tools": [], "time": start},
        {
            "type": "turn.prompt",
            "agentId": agent,
            "time": start + 100,
            "turnId": 2,
            "input": CANARY,
        },
        {
            "type": "context.append_loop_event",
            "agentId": agent,
            "time": start + 500,
            "event": {"type": "tool.call", "name": "read_file", "arguments": CANARY},
        },
        {**_usage("turn", start + 1000), "agentId": agent},
        {
            "type": "turn.ended",
            "agentId": agent,
            "time": start + 2000,
            "turnId": 2,
            "reason": "completed",
        },
        {**_usage("prediction", start + 2100), "agentId": agent},
        {**_usage("session", start + 2200), "agentId": agent},
        {"type": "full_compaction.complete", "agentId": agent, "time": start + 2300},
    ]


def _imported_fixture(
    home: Path,
    custom: dict | None = None,
    *,
    resumed: bool = True,
    migrated: bool = True,
    session_id: str = "ses_kimi-1",
    state: dict | None = None,
) -> Path:
    """An imported Kimi Code session, as ``migration-legacy`` writes it.

    ``migrated`` mimics the resumed runtime rewriting the Wire 1.0 journal to 1.5.
    """
    session = home / "sessions" / "work-key" / session_id
    session.mkdir(parents=True)
    marker = (
        custom
        if custom is not None
        else {"imported_from_kimi_cli": True, "kimi_cli_session_id": "kimi-1"}
    )
    agents = {
        "main": {
            "type": "main",
            "homedir": f"/private/{CANARY}",
            "parentAgentId": None,
        },
        "legacy-worker": {
            "type": "sub",
            "parentAgentId": "main",
            "labels": {"parentAgentId": "main"},
        },
    }
    (session / "state.json").write_text(
        json.dumps(
            {
                "id": session_id,
                "version": 2,
                "cwd": f"/work/{CANARY}",
                "createdAt": IMPORTED_AT,
                "title": CANARY,
                "lastPrompt": CANARY,
                "agents": agents,
                "custom": {
                    **marker,
                    "kimi_cli_source_path": f"/private/{CANARY}",
                    "imported_at": "2026-11-17T10:00:00.000Z",
                },
                **(state or {}),
            }
        ),
        encoding="utf-8",
    )
    version = "1.5" if resumed or migrated else "1.0"
    for agent in ("main", "legacy-worker"):
        records = _imported_records(agent)
        if resumed and agent == "main":
            records += _resumed_records(agent)
        _write_code_wire(session, agent, *records, version=version)
    return session


def test_kimi_code_imported_session_counts_only_post_import_usage(
    tmp_path: Path,
) -> None:
    _imported_fixture(tmp_path)
    snapshot = KimiAdapter().collect([("desktop", tmp_path)], [("demo", "/work")])

    # The legacy subagent holds only imported history, so it has no conversation.
    [row] = snapshot.conversations
    assert row["id"] == "kimi:code:ses_kimi-1"
    assert row["project"] == "demo"
    assert (row["model_calls"], row["total_tokens"]) == (3, 57)
    assert (row["iterations"], row["tool_calls"], row["compactions"]) == (1, 1, 1)
    # Timing and event counts start after the import, at the first resumed record.
    assert row["event_count"] == 9  # The metadata line and eight resumed records.
    assert (
        row["started_at"] == datetime.fromtimestamp(RESUMED_AT / 1000, UTC).isoformat()
    )
    [turn] = snapshot.turns
    assert (turn["status"], turn["model_calls"], turn["total_tokens"]) == (
        "completed",
        1,
        19,
    )
    assert [call["turn_id"] for call in snapshot.model_calls] == [
        turn["id"],
        None,
        None,
    ]
    assert snapshot.subagents == []
    assert snapshot.malformed_records == 0
    assert CANARY not in json.dumps(snapshot.to_dict())


@pytest.mark.parametrize("migrated", [True, False])
def test_kimi_code_imported_session_without_post_import_activity_is_empty(
    tmp_path: Path, migrated: bool
) -> None:
    _imported_fixture(tmp_path, resumed=False, migrated=migrated)

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    assert snapshot.conversations == snapshot.turns == snapshot.model_calls == []
    assert snapshot.malformed_records == 0


@pytest.mark.parametrize(
    "custom",
    [
        {"imported_from_kimi_cli": True, "kimi_cli_session_id": "kimi-1"},
        {"imported_from": "claude-code", "imported_source_id": "kimi-1"},
        {"imported_from": "codex", "imported_source_id": "kimi-1"},
    ],
)
def test_kimi_code_import_of_a_collected_session_is_not_counted_twice(
    tmp_path: Path, custom: dict
) -> None:
    legacy, modern = tmp_path / ".kimi", tmp_path / ".kimi-code"
    _fixture(legacy)
    _imported_fixture(modern, custom)
    sources = [("desktop", legacy), ("desktop", modern)]

    snapshot = KimiAdapter().collect(sources)
    rows = {row["external_id"]: row for row in snapshot.conversations}
    assert set(rows) == {"kimi-1", "code:ses_kimi-1"}
    # The original keeps its usage; the import adds only what came after it.
    assert rows["kimi-1"]["total_tokens"] == 19
    assert rows["code:ses_kimi-1"]["total_tokens"] == 57
    assert sum(row["total_tokens"] for row in snapshot.model_calls) == 19 + 57
    if "imported_from" in custom:
        return  # Claude Code and Codex originals are collected by their providers.

    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        first = ingest_snapshot(engine, snapshot)
        second = ingest_snapshot(engine, KimiAdapter().collect(sources))
        assert (first.written, second.written, second.skipped) == (2, 0, 2)
        stored = read_table(engine, "model_calls")
        assert sum(row["total_tokens"] for row in stored) == 19 + 57
        for table in TABLES:
            assert CANARY not in str(read_table(engine, table))
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "custom",
    [
        {"imported_from_kimi_cli": "yes"},
        {"imported_from_kimi_cli": 1},
        {"imported_from_kimi_cli": 0},
        {"imported_from": "yes"},
        {"imported_from": ""},
        {"imported_from": ["codex"]},
        {"imported_from": f"https://host/{CANARY}"},
    ],
)
def test_kimi_code_ambiguous_import_marker_still_skips_the_import_copy(
    tmp_path: Path, custom: dict
) -> None:
    _imported_fixture(tmp_path, custom)

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    [row] = snapshot.conversations
    assert (row["model_calls"], row["total_tokens"], row["iterations"]) == (3, 57, 1)
    # A marker that is neither true nor a source name is reported, never trusted
    # to mean the session is native.
    assert snapshot.malformed_records == 1
    assert CANARY not in json.dumps(snapshot.to_dict())


@pytest.mark.parametrize(
    "custom",
    [
        {"imported_from_kimi_cli": False},
        {"imported_from": False},
        {"imported_from_kimi_cli": None, "imported_from": None},
    ],
)
def test_kimi_code_false_or_null_import_marker_means_native(
    tmp_path: Path, custom: dict
) -> None:
    _code_fixture(tmp_path, custom)

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    main, worker = snapshot.conversations
    assert (main["total_tokens"], worker["total_tokens"]) == (76, 19)
    assert len(snapshot.turns) == 3
    assert snapshot.malformed_records == 0


def test_kimi_code_resumed_records_end_the_import_copy(tmp_path: Path) -> None:
    session = _imported_fixture(tmp_path, resumed=False)
    imported = _imported_records("main")
    # Records after the first resumed one are never treated as imported, even
    # when they share an import record type, and imported-looking lines that
    # follow a resumed record are validated as Kimi Code records.
    _write_code_wire(
        session,
        "main",
        *imported,
        *_resumed_records("main")[:2],
        imported[0],
        {"type": "tools.update_store", "agentId": "main", "time": RESUMED_AT + 150},
        CANARY,
        version="1.5",
    )

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    [row] = snapshot.conversations
    assert row["iterations"] == 1
    assert row["event_count"] == 5  # Metadata, two resumed, two late records.
    assert snapshot.turns[0]["status"] == "in-progress"
    # The turn.prompt without turnId and the non-object line are malformed.
    assert snapshot.malformed_records == 2
    assert CANARY not in json.dumps(snapshot.to_dict())


FORKED_AT = 1795099000000  # Time of the fork's ``forked`` records.


def _wire_records(session: Path, agent: str) -> list[dict]:
    wire = session / "agents" / agent / "wire.jsonl"
    return [json.loads(line) for line in wire.read_text().splitlines()]


def _fork_records(agent: str, start: int, turn: int = 2) -> list[dict]:
    """Records a fork writes itself: one turn with a tool call and 19 tokens."""
    return [
        {
            "type": "turn.prompt",
            "agentId": agent,
            "time": start,
            "turnId": turn,
            "input": CANARY,
        },
        {
            "type": "context.append_loop_event",
            "agentId": agent,
            "time": start + 100,
            "event": {"type": "tool.call", "name": "grep", "arguments": CANARY},
        },
        {
            **_usage("turn", start + 200),
            "agentId": agent,
            "usage": {"inputOther": 7, "inputCacheRead": 6, "output": 6},
        },
        {
            "type": "turn.ended",
            "agentId": agent,
            "time": start + 300,
            "turnId": turn,
            "reason": "completed",
        },
    ]


def _fork(
    source: Path,
    fork_id: str,
    own: Mapping[str, Sequence[object]] | None = None,
    *,
    keep: dict[str, int] | None = None,
    time: int = FORKED_AT,
) -> Path:
    """A fork of ``source``, as Kimi Code 2.9.0 ``fork`` writes it.

    A whole fork copies every file except ``state.json`` and appends a ``forked``
    record to each agent wire. A fork at a turn (``keep``: records kept per agent
    after the metadata line) rewrites each retained wire with its slice and a
    ``forked`` record, and drops agents with an empty slice. ``own`` then holds the
    records each agent of the fork writes itself.
    """
    state = json.loads((source / "state.json").read_text())
    # Kimi Code names the directory after the session ID, ``session_<uuid>``.
    fork = source.with_name(
        fork_id if fork_id.startswith("session_") else f"session_{fork_id}"
    )
    agents = {}
    for agent, meta in state["agents"].items():
        # Copied lines stay byte for byte, malformed ones included.
        lines = (source / "agents" / agent / "wire.jsonl").read_text().splitlines()
        if keep is not None:
            lines = lines[: 1 + keep.get(agent, 0)]
            if len(lines) == 1:
                continue
        marker = {"type": "forked", "agentId": agent, "time": time}
        wire = fork / "agents" / agent / "wire.jsonl"
        wire.parent.mkdir(parents=True)
        wire.write_text(
            "".join(
                f"{line}\n"
                for line in (
                    *lines,
                    *(json.dumps(r) for r in (marker, *(own or {}).get(agent, []))),
                )
            ),
            encoding="utf-8",
        )
        agents[agent] = {
            "type": "main" if agent == "main" else "sub",
            "parentAgentId": None if agent == "main" else "main",
            "labels": meta.get("labels", {}),
        }
    custom = {
        key: value for key, value in state.get("custom", {}).items() if key != "goal"
    }
    (fork / "state.json").write_text(
        json.dumps(
            {
                "id": fork_id,
                "version": 2,
                "cwd": state["cwd"],
                "createdAt": time + 1,
                "title": f"Fork: {CANARY}",
                "forkedFrom": state["id"],
                "agents": agents,
                "custom": custom,
            }
        ),
        encoding="utf-8",
    )
    return fork


def _rows(snapshot) -> dict[str, dict]:
    return {row["external_id"]: row for row in snapshot.conversations}


def test_kimi_code_whole_fork_counts_only_records_after_its_marker(
    tmp_path: Path,
) -> None:
    source = _code_fixture(tmp_path)
    _fork(source, "session_fork-1", {"main": _fork_records("main", FORKED_AT + 10)})

    snapshot = KimiAdapter().collect([("desktop", tmp_path)], [("demo", "/work")])
    rows = _rows(snapshot)
    assert rows["code:kimi-1"]["total_tokens"] == 76
    fork = rows["code:session_fork-1"]
    assert fork["project"] == "demo"
    assert (fork["model_calls"], fork["total_tokens"], fork["iterations"]) == (1, 19, 1)
    # The event count still covers the copy: 13 source events, the marker, and 4.
    assert (fork["tool_calls"], fork["compactions"], fork["event_count"]) == (1, 0, 18)
    # The fork's worker holds only copied history: a conversation without usage.
    worker = rows["code:session_fork-1:agent:worker"]
    assert (worker["model_calls"], worker["total_tokens"], worker["iterations"]) == (
        0,
        0,
        0,
    )
    assert (worker["tool_calls"], worker["event_count"]) == (0, 5)
    assert (
        worker["started_at"]
        == worker["ended_at"]
        == datetime.fromtimestamp(FORKED_AT / 1000, UTC).isoformat()
    )
    assert (
        fork["started_at"]
        == datetime.fromtimestamp((FORKED_AT + 10) / 1000, UTC).isoformat()
    )
    assert sum(row["total_tokens"] for row in snapshot.model_calls) == 76 + 19 + 19
    [turn] = [row for row in snapshot.turns if row["conversation_id"] == fork["id"]]
    assert (turn["status"], turn["model_calls"], turn["tool_calls"]) == (
        "completed",
        1,
        1,
    )
    assert {
        edge["child_thread_id"]: edge["tokens_used"] for edge in snapshot.subagents
    } == {"code:kimi-1:agent:worker": 19, "code:session_fork-1:agent:worker": 0}
    assert snapshot.malformed_records == 0
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_kimi_code_fork_at_a_turn_counts_only_its_own_records(tmp_path: Path) -> None:
    source = _code_fixture(tmp_path)
    own = {
        "main": _fork_records("main", FORKED_AT + 10),
        "worker": _fork_records("worker", FORKED_AT + 20, turn=1),
    }
    # The first main turn and the worker turn are copied; the second is not.
    _fork(source, "session_fork-1", own, keep={"main": 6, "worker": 3})

    rows = _rows(KimiAdapter().collect([("desktop", tmp_path)]))
    assert rows["code:session_fork-1"]["total_tokens"] == 19
    assert rows["code:session_fork-1:agent:worker"]["total_tokens"] == 19
    assert rows["code:session_fork-1"]["iterations"] == 1


def test_kimi_code_fork_of_a_fork_counts_each_generation_once(tmp_path: Path) -> None:
    source = _code_fixture(tmp_path)
    first = _fork(
        source, "session_fork-1", {"main": _fork_records("main", FORKED_AT + 10)}
    )
    later = FORKED_AT + 5000
    _fork(
        first,
        "session_fork-2",
        {"main": _fork_records("main", later + 10, turn=3)[:3]},
        time=later,
    )
    wire = _wire_records(first.with_name("session_fork-2"), "main")
    assert [record["type"] for record in wire].count("forked") == 2

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    rows = _rows(snapshot)
    assert rows["code:kimi-1"]["total_tokens"] == 76
    assert rows["code:session_fork-1"]["total_tokens"] == 19
    second = rows["code:session_fork-2"]
    assert (second["model_calls"], second["total_tokens"]) == (1, 19)
    assert (second["iterations"], second["event_count"]) == (1, 22)
    [turn] = [row for row in snapshot.turns if row["conversation_id"] == second["id"]]
    assert turn["status"] == "in-progress"
    assert sum(row["total_tokens"] for row in snapshot.model_calls) == 76 + 19 + 19 + 19
    assert snapshot.malformed_records == 0


@pytest.mark.parametrize(
    "custom",
    [
        None,
        {"imported_from": "codex", "imported_source_id": "kimi-1", "goal": CANARY},
        {"imported_from_kimi_cli": "yes"},
    ],
)
def test_kimi_code_fork_of_an_imported_session_counts_its_own_records(
    tmp_path: Path, custom: dict | None
) -> None:
    source = _imported_fixture(tmp_path, custom)
    _fork(
        source,
        "session_fork-1",
        {
            "main": _fork_records("main", FORKED_AT + 10),
            "legacy-worker": _fork_records("legacy-worker", FORKED_AT + 20, turn=0),
        },
    )
    fork_state = json.loads(
        (source.with_name("session_fork-1") / "state.json").read_text()
    )
    # The fork inherits the source's import marker, which says nothing about it.
    assert fork_state["custom"].keys() & {"imported_from", "imported_from_kimi_cli"}

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    rows = _rows(snapshot)
    assert rows["code:ses_kimi-1"]["total_tokens"] == 57
    fork, worker = (
        rows["code:session_fork-1"],
        rows["code:session_fork-1:agent:legacy-worker"],
    )
    assert (fork["model_calls"], fork["total_tokens"], fork["iterations"]) == (1, 19, 1)
    # A fork's own turn.prompt and turn.ended are never taken for an import copy.
    assert (worker["iterations"], worker["total_tokens"]) == (1, 19)
    [edge] = snapshot.subagents
    assert edge["child_thread_id"] == worker["external_id"]
    # Only the source reports an ambiguous marker; the fork's copy is not re-read.
    assert snapshot.malformed_records == (
        1 if custom and "yes" in custom.values() else 0
    )
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_kimi_code_fork_is_read_without_its_deleted_source(tmp_path: Path) -> None:
    source = _code_fixture(tmp_path)
    _fork(source, "session_fork-1", {"main": _fork_records("main", FORKED_AT + 10)})
    shutil.rmtree(source)

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    assert {
        row["external_id"]: row["total_tokens"] for row in snapshot.conversations
    } == {"code:session_fork-1": 19, "code:session_fork-1:agent:worker": 0}
    assert snapshot.malformed_records == 0


def test_kimi_code_fork_without_own_records_has_no_usage(tmp_path: Path) -> None:
    _fork(_code_fixture(tmp_path), "session_fork-1")

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    rows = _rows(snapshot)
    # Each fork conversation remains, so it replaces a copy stored before forks
    # were separated, but none of the copied activity is counted again.
    assert {key: row["total_tokens"] for key, row in rows.items()} == {
        "code:kimi-1": 76,
        "code:kimi-1:agent:worker": 19,
        "code:session_fork-1": 0,
        "code:session_fork-1:agent:worker": 0,
    }
    fork_ids = {rows[key]["id"] for key in rows if "session_fork-1" in key}
    for table in ("turns", "model_calls", "tool_calls", "compaction_events"):
        rows_of = getattr(snapshot, table)
        assert not [row for row in rows_of if row["conversation_id"] in fork_ids]
    assert snapshot.malformed_records == 0


def test_kimi_code_fork_being_copied_is_not_collected(tmp_path: Path) -> None:
    # Kimi Code writes the fork's state.json after every copied wire and marker.
    fork = _fork(_code_fixture(tmp_path), "session_fork-1")
    (fork / "state.json").unlink()
    (fork / "agents" / "main" / "wire.jsonl").write_text(
        "".join(
            json.dumps(record) + "\n"
            for record in _wire_records(
                tmp_path / "sessions/work-key/session_kimi-1", "main"
            )[:4]
        ),
        encoding="utf-8",
    )

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    assert set(_rows(snapshot)) == {"code:kimi-1", "code:kimi-1:agent:worker"}
    assert snapshot.malformed_records == 0


def test_kimi_code_subagent_started_by_a_fork_is_read_in_full(
    tmp_path: Path,
) -> None:
    fork = _fork(
        _code_fixture(tmp_path),
        "session_fork-1",
        {"main": _fork_records("main", FORKED_AT + 10)},
    )
    state = json.loads((fork / "state.json").read_text())
    state["agents"]["helper"] = {"type": "sub", "labels": {"parentAgentId": "main"}}
    (fork / "state.json").write_text(json.dumps(state), encoding="utf-8")
    _write_code_wire(fork, "helper", *_fork_records("helper", FORKED_AT + 50, turn=0))

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    helper = _rows(snapshot)["code:session_fork-1:agent:helper"]
    assert (helper["total_tokens"], helper["iterations"]) == (19, 1)
    assert {edge["child_thread_id"] for edge in snapshot.subagents} == {
        "code:kimi-1:agent:worker",
        "code:session_fork-1:agent:worker",
        "code:session_fork-1:agent:helper",
    }
    assert snapshot.malformed_records == 0


@pytest.mark.parametrize(
    ("marker", "malformed"),
    [
        ({"type": "forked", "agentId": "main", "time": FORKED_AT}, 0),
        ({"type": "forked", "agentId": "main"}, 1),
        ({"type": "forked", "agentId": "main", "time": CANARY}, 1),
        ({"type": "forked", "agentId": "worker", "time": FORKED_AT}, 1),
    ],
)
def test_kimi_code_repeated_or_malformed_fork_markers_still_end_the_copy(
    tmp_path: Path, marker: dict, malformed: int
) -> None:
    fork = _fork(
        _code_fixture(tmp_path),
        "session_fork-1",
        {"main": [marker, *_fork_records("main", FORKED_AT + 10)]},
    )
    assert [r["type"] for r in _wire_records(fork, "main")].count("forked") == 2

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    assert _rows(snapshot)["code:session_fork-1"]["total_tokens"] == 19
    assert snapshot.malformed_records == malformed
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_kimi_code_malformed_lines_of_the_copied_history_are_not_reported_again(
    tmp_path: Path,
) -> None:
    source = _code_fixture(tmp_path)
    wire = source / "agents" / "main" / "wire.jsonl"
    with wire.open("a", encoding="utf-8") as handle:
        handle.write(CANARY + "\n")
    _fork(
        source, "session_fork-1", {"main": [*_fork_records("main", FORKED_AT + 10), []]}
    )

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    # One copied line per session, plus the fork's own malformed line.
    assert snapshot.malformed_records == 2
    assert _rows(snapshot)["code:session_fork-1"]["total_tokens"] == 19


@pytest.mark.parametrize("forked_from", [42, "", f"/private/{CANARY}", True])
def test_kimi_code_malformed_fork_source_still_separates_the_copy(
    tmp_path: Path, forked_from: object
) -> None:
    fork = _fork(
        _code_fixture(tmp_path),
        "session_fork-1",
        {"main": _fork_records("main", FORKED_AT + 10)},
    )
    state = json.loads((fork / "state.json").read_text())
    (fork / "state.json").write_text(
        json.dumps({**state, "forkedFrom": forked_from}), encoding="utf-8"
    )

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    assert _rows(snapshot)["code:session_fork-1"]["total_tokens"] == 19
    assert snapshot.malformed_records == 1
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_kimi_code_fork_marker_outside_a_fork_is_an_ordinary_record(
    tmp_path: Path,
) -> None:
    source = _code_fixture(tmp_path)
    records = _wire_records(source, "main")
    marker = {"type": "forked", "agentId": "main", "time": FORKED_AT}
    _write_code_wire(source, "main", *records[1:4], marker, *records[4:])

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    main = _rows(snapshot)["code:kimi-1"]
    # Only a fork's markers end a copy; elsewhere it is read as before forks were
    # separated, so the event count of stored copies stays comparable.
    assert (main["total_tokens"], main["event_count"]) == (76, 14)
    assert snapshot.malformed_records == 0


def test_kimi_code_fork_marker_before_the_metadata_rejects_the_wire(
    tmp_path: Path,
) -> None:
    fork = _fork(
        _code_fixture(tmp_path),
        "session_fork-1",
        {"main": _fork_records("main", FORKED_AT + 10)},
    )
    wire = fork / "agents" / "main" / "wire.jsonl"
    lines = wire.read_text().splitlines()
    marker = next(line for line in lines if '"forked"' in line)
    wire.write_text(
        "\n".join([marker, *(line for line in lines if line != marker)]) + "\n",
        encoding="utf-8",
    )

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    assert "code:session_fork-1" not in _rows(snapshot)
    assert snapshot.malformed_records == 1


def test_kimi_code_fork_ingestion_is_idempotent_in_any_collection_order(
    tmp_path: Path,
) -> None:
    source_home, fork_home = tmp_path / "source", tmp_path / "fork"
    source = _code_fixture(source_home)
    fork = _fork(
        source, "session_fork-1", {"main": _fork_records("main", FORKED_AT + 10)}
    )
    target = fork_home / fork.relative_to(source_home)
    target.parent.mkdir(parents=True)
    fork.rename(target)
    orders = (
        [("desktop", source_home), ("desktop", fork_home)],
        [("desktop", fork_home), ("desktop", source_home)],
    )
    snapshots = [KimiAdapter().collect(sources) for sources in orders]
    assert _rows(snapshots[0]) == _rows(snapshots[1])

    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        first = ingest_snapshot(engine, snapshots[0])
        second = ingest_snapshot(engine, snapshots[1])
        assert (first.written, second.written, second.skipped) == (4, 0, 4)
        stored = read_table(engine, "model_calls")
        assert sum(row["total_tokens"] for row in stored) == 76 + 19 + 19
        for table in TABLES:
            assert CANARY not in str(read_table(engine, table))
    finally:
        engine.dispose()


def test_kimi_code_fork_keeps_the_copy_with_more_own_records(tmp_path: Path) -> None:
    for machine, own in (("a", 3), ("b", 4)):
        _fork(
            _code_fixture(tmp_path / machine),
            "session_fork-1",
            {"main": _fork_records("main", FORKED_AT + 10)[:own]},
        )
    snapshot = KimiAdapter().collect([("a", tmp_path / "a"), ("b", tmp_path / "b")])
    fork = _rows(snapshot)["code:session_fork-1"]
    assert (fork["source_machine"], fork["event_count"]) == ("b", 18)
    assert (fork["iterations"], fork["total_tokens"]) == (1, 19)


def test_kimi_code_fork_copies_stored_before_separation_are_replaced(
    tmp_path: Path,
) -> None:
    fork = _fork(
        _code_fixture(tmp_path),
        "session_fork-1",
        {"main": _fork_records("main", FORKED_AT + 10)},
    )
    state_path = fork / "state.json"
    state = json.loads(state_path.read_text())
    # Without forkedFrom, the fork reads as version 3 read it: copy included.
    state_path.write_text(
        json.dumps({key: value for key, value in state.items() if key != "forkedFrom"}),
        encoding="utf-8",
    )
    legacy = KimiAdapter().collect([("desktop", tmp_path)])
    for row in legacy.conversations:
        row["normalization_version"] = 3
    assert sum(row["total_tokens"] for row in legacy.model_calls) == 2 * (76 + 19) + 19
    database = tmp_path / "usage.sqlite"
    engine = create_database_engine(database)
    try:
        ingest_snapshot(engine, legacy)
    finally:
        engine.dispose()
    state_path.write_text(json.dumps(state), encoding="utf-8")

    result = CliRunner().invoke(
        app,
        [
            *("collect", "--provider", "kimi", "--database", str(database)),
            *("--source", f"desktop={tmp_path}"),
        ],
    )
    assert result.exit_code == 0, result.output
    engine = create_database_engine(database)
    try:
        rows = {
            row["id"]: (row["normalization_version"], row["total_tokens"])
            for row in read_table(engine, "conversations")
        }
        assert rows == {
            "kimi:code:kimi-1": (4, 76),
            "kimi:code:kimi-1:agent:worker": (4, 19),
            "kimi:code:session_fork-1": (4, 19),
            "kimi:code:session_fork-1:agent:worker": (4, 0),
        }
        stored = read_table(engine, "model_calls")
        assert sum(row["total_tokens"] for row in stored) == 76 + 19 + 19
    finally:
        engine.dispose()


def test_kimi_code_imported_session_post_import_subagent_is_linked(
    tmp_path: Path,
) -> None:
    session = _imported_fixture(tmp_path)
    state = json.loads((session / "state.json").read_text())
    state["agents"]["runtime-worker"] = {
        "type": "sub",
        "labels": {"parentAgentId": "main"},
    }
    (session / "state.json").write_text(json.dumps(state), encoding="utf-8")
    _write_code_wire(
        session,
        "runtime-worker",
        {"type": "turn.prompt", "time": RESUMED_AT + 300, "turnId": 0},
        _usage("turn", RESUMED_AT + 400),
        {
            "type": "turn.ended",
            "time": RESUMED_AT + 600,
            "turnId": 0,
            "reason": "completed",
        },
    )

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    assert [row["external_id"] for row in snapshot.conversations] == [
        "code:ses_kimi-1",
        "code:ses_kimi-1:agent:runtime-worker",
    ]
    [edge] = snapshot.subagents
    assert edge["parent_thread_id"] == "code:ses_kimi-1"
    assert edge["tokens_used"] == 19
    assert snapshot.malformed_records == 0


def test_kimi_code_rejects_malformed_records_without_retaining_content(
    tmp_path: Path,
) -> None:
    session = _code_fixture(tmp_path)
    wire = session / "agents" / "main" / "wire.jsonl"
    bad_state = session.with_name("session_bad")
    bad_state.mkdir()
    (bad_state / "state.json").write_text(CANARY, encoding="utf-8")
    with wire.open("a", encoding="utf-8") as handle:
        handle.write(CANARY + "\n")
        for record in (
            [],
            {"type": [], "time": 1795098853000},
            {**_usage("turn"), "usage": {"output": CANARY}},
            {**_usage("turn"), "model": f"https://host/{CANARY}"},
            {**_usage("turn"), "time": 10**80},
            {**_usage("turn"), "agentId": "worker"},
            {
                "type": "turn.prompt",
                "time": 1795098853000,
                "turnId": f"/private/{CANARY}",
            },
        ):
            handle.write(json.dumps(record) + "\n")

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    assert snapshot.malformed_records == 9
    assert sum(row["model_calls"] for row in snapshot.conversations) == 5
    assert CANARY not in json.dumps(snapshot.to_dict())


@pytest.mark.parametrize("version", ["1.10", "2.0"])
def test_kimi_code_checks_wire_version_and_rejects_symlinked_state(
    tmp_path: Path, version: str
) -> None:
    session = _code_fixture(tmp_path)
    _write_code_wire(session, "main", version=version)
    with pytest.raises(
        UnsupportedProviderFormat, match="Unknown Kimi Code wire version"
    ):
        KimiAdapter().collect([("desktop", tmp_path)])

    state = session / "state.json"
    target = tmp_path / "outside.json"
    state.rename(target)
    state.symlink_to(target)
    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    assert snapshot.malformed_records == 1
    assert not snapshot.conversations


def test_kimi_code_picks_the_more_complete_copy_and_ingests_it_idempotently(
    tmp_path: Path,
) -> None:
    original = _code_fixture(tmp_path / "original")
    _code_fixture(tmp_path / "copy")
    (original / "agents" / "worker" / "wire.jsonl").unlink()
    sources = [("a", tmp_path / "original"), ("b", tmp_path / "copy")]
    snapshot = KimiAdapter().collect(sources)

    # Each conversation keeps its copy with the greatest storage rank: the identical
    # main copy stays with the first machine, the worker exists only on the second.
    assert snapshot.duplicate_conversations == 1
    assert {
        row["external_id"]: row["source_machine"] for row in snapshot.conversations
    } == {"code:kimi-1": "a", "code:kimi-1:agent:worker": "b"}
    assert [edge["source_machine"] for edge in snapshot.subagents] == ["b"]
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        first = ingest_snapshot(engine, snapshot)
        second = ingest_snapshot(engine, KimiAdapter().collect(sources))
        assert (first.written, second.written, second.skipped) == (2, 0, 2)
        assert len(read_table(engine, "subagents")) == 1
        for table in TABLES:
            assert CANARY not in str(read_table(engine, table))

        output = tmp_path / "exports"
        paths = export_csv(engine, output)
        dashboard = output / "dashboard.html"
        generate_dashboard(engine, dashboard)
        for path in [*paths, dashboard]:
            assert CANARY not in path.read_text(encoding="utf-8")
    finally:
        engine.dispose()


def test_kimi_code_default_and_override_are_detected_by_cli(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("KIMI_CODE_HOME", raising=False)
    runner = CliRunner()
    modern = tmp_path / ".kimi-code"
    _code_fixture(modern)

    def kimi_status() -> str:
        result = runner.invoke(app, ["providers", "--json"])
        assert result.exit_code == 0, result.output
        assert str(tmp_path) not in result.output
        assert CANARY not in result.output
        diagnostics = json.loads(result.output)["providers"]
        return next(row["status"] for row in diagnostics if row["name"] == "kimi")

    assert kimi_status() == "compatible"
    _fixture(tmp_path / ".kimi")
    moved = tmp_path / "custom-store"
    modern.rename(moved)
    monkeypatch.setenv("KIMI_CODE_HOME", str(moved))
    assert kimi_status() == "degraded"  # The legacy fixture has one malformed line.

    for provider in ("kimi", "all"):
        db = tmp_path / f"{provider}.sqlite"
        result = runner.invoke(
            app, ["collect", "--provider", provider, "--database", str(db)]
        )
        assert result.exit_code == 0, result.output
        engine = create_database_engine(db)
        try:
            assert {row["id"] for row in read_table(engine, "conversations")} == {
                "kimi:kimi-1",
                "kimi:code:kimi-1",
                "kimi:code:kimi-1:agent:worker",
            }
        finally:
            engine.dispose()
