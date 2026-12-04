from __future__ import annotations

import json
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


def test_kimi_code_skips_forks_of_imported_sessions(tmp_path: Path) -> None:
    # A fork copies its source's wires and custom marker, so its usage before the
    # fork is the source's: keep the whole fork out until forks are separated.
    _imported_fixture(tmp_path)
    _imported_fixture(
        tmp_path,
        session_id="session_fork-1",
        state={"forkedFrom": "ses_kimi-1"},
    )

    snapshot = KimiAdapter().collect([("desktop", tmp_path)])
    assert [row["external_id"] for row in snapshot.conversations] == ["code:ses_kimi-1"]
    assert snapshot.malformed_records == 0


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
