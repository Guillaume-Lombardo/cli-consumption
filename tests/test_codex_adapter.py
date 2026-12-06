from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import cli_consumption.adapters.codex as codex_module
from cli_consumption.adapters._shared import ProviderDataLimitError
from cli_consumption.adapters.codex import (
    MAX_BIGINT,
    CodexAdapter,
    _agent_role,
    _integer_or_none,
    _subagent_status,
    _work_item_status,
    infer_project,
    parse_timestamp,
)
from cli_consumption.models import Snapshot


def test_collects_and_deduplicates_copied_rollouts(
    tmp_path: Path, rollout_factory
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    rollout_factory(first)
    rollout_factory(second, extra_event=True)

    snapshot = CodexAdapter().collect(
        [("desktop", first), ("laptop", second)],
        [("acme", "/srv/work/acme")],
    )

    assert snapshot.duplicate_conversations == 1
    assert len(snapshot.conversations) == 1
    conversation = snapshot.conversations[0]
    assert conversation["source_machine"] == "laptop"
    assert conversation["project"] == "acme"
    assert conversation["source"] == "local-jsonl"
    assert conversation["models"] == ["gpt-5.6"]
    assert conversation["uncached_input_tokens"] == 50
    assert conversation["visible_output_tokens"] == 15
    assert snapshot.model_calls[0]["model"] == "gpt-5.6"
    assert snapshot.model_calls[0]["cached_input_tokens"] == 40
    assert snapshot.tool_calls[0]["tool_name"] == "exec_command"
    assert snapshot.work_items == [
        {
            "id": "codex:conversation-1:work:1",
            "conversation_id": "codex:conversation-1",
            "turn_id": "codex:conversation-1:turn-1",
            "sequence": 1,
            "kind": "command",
            "tool_name": None,
            "started_at_ms": 1000,
            "completed_at_ms": 2000,
            "duration_ms": 1000,
            "status": "completed",
        }
    ]
    assert snapshot.context_samples[0]["input_tokens"] == 100
    assert snapshot.context_samples[0]["context_window_tokens"] == 1000
    assert snapshot.turn_settings[0]["effort"] == "high"
    assert snapshot.turn_settings[0]["collaboration_mode"] == "default"
    assert snapshot.turn_settings[0]["service_tier"] == "priority"
    assert snapshot.compaction_events[0]["timestamp"] == "2026-08-25T10:00:05+00:00"
    assert "secret value" not in str(snapshot.to_dict())


def test_collects_an_interrupted_turn(tmp_path: Path, rollout_factory) -> None:
    rollout = rollout_factory(tmp_path)
    with rollout.open("a", encoding="utf-8") as handle:
        for index, event_type in enumerate(("task_started", "turn_aborted"), start=10):
            event = {
                "timestamp": f"2026-08-25T10:00:{index}Z",
                "type": "event_msg",
                "payload": {
                    "type": event_type,
                    "turn_id": "interrupted",
                    "model": "gpt-5.6",
                    "reason": "privacy canary",
                },
            }
            handle.write(json.dumps(event) + "\n")

    snapshot = CodexAdapter().collect([("machine", tmp_path)])

    assert [turn["status"] for turn in snapshot.turns] == ["completed", "aborted"]
    assert "privacy canary" not in str(snapshot.to_dict())


def test_incremental_collection_streams_deterministic_bounded_batches(
    tmp_path: Path, rollout_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "codex"
    rollout_factory(home, "conversation-b")
    rollout_factory(home, "conversation-a")
    rollout_factory(home, "conversation-c")
    monkeypatch.setattr(codex_module, "INCREMENTAL_CANDIDATES_PER_BATCH", 1)

    batches = list(CodexAdapter().collect_incrementally([("desktop", home)]))
    snapshots = [batch.snapshot for batch in batches if batch.snapshot.conversations]

    assert [snapshot.conversations[0]["external_id"] for snapshot in snapshots] == [
        "conversation-a",
        "conversation-b",
        "conversation-c",
    ]
    assert all(len(snapshot.conversations) == 1 for snapshot in snapshots)
    assert "secret value" not in str([snapshot.to_dict() for snapshot in snapshots])


def test_each_rollout_is_charged_to_the_read_budget_once(
    tmp_path: Path, rollout_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    on_disk = rollout_factory(first).stat().st_size
    on_disk += rollout_factory(second, extra_event=True).stat().st_size
    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_READ_BYTES", on_disk
    )

    snapshot = CodexAdapter().collect([("desktop", first), ("laptop", second)])

    assert snapshot.duplicate_conversations == 1
    assert snapshot.conversations[0]["source_machine"] == "laptop"

    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_READ_BYTES", on_disk - 1
    )
    with pytest.raises(ProviderDataLimitError, match="provider_read_limit_exceeded"):
        CodexAdapter().collect([("desktop", first), ("laptop", second)])


def test_incremental_collection_subdivides_only_aggregate_read_limits(
    tmp_path: Path, rollout_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "codex"
    first = rollout_factory(home, "conversation-a")
    second = rollout_factory(home, "conversation-b")
    single_rollout_read = max(first.stat().st_size, second.stat().st_size)
    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_READ_BYTES",
        single_rollout_read + 1,
    )

    batches = list(CodexAdapter().collect_incrementally([("desktop", home)]))
    snapshots = [batch.snapshot for batch in batches if batch.snapshot.conversations]

    assert [len(snapshot.conversations) for snapshot in snapshots] == [1, 1]


def test_incremental_collection_never_mutates_subagent_scopes(
    tmp_path: Path, rollout_factory
) -> None:
    home = tmp_path / "codex"
    rollout_factory(home)
    with closing(sqlite3.connect(home / "state_5.sqlite")) as connection:
        connection.executescript(
            """
            CREATE TABLE thread_spawn_edges (
                parent_thread_id, child_thread_id, status
            );
            CREATE TABLE threads (
                id, created_at_ms, updated_at_ms, agent_role, tokens_used
            );
            INSERT INTO thread_spawn_edges VALUES ('parent', 'child', 'done');
            INSERT INTO threads VALUES ('child', 1, 2, 'worker', 3);
            """
        )
        connection.commit()

    batches = list(CodexAdapter().collect_incrementally([("desktop", home)]))

    assert len(batches) == 1
    assert batches[0].snapshot.conversations
    assert batches[0].snapshot.subagents == []
    assert batches[0].authoritative_subagent_scopes == frozenset()


def test_project_inference_falls_back_to_repository_then_safe_category() -> None:
    assert infer_project({"git": {"repository_url": "git@host:org/repo.git"}}, []) == (
        "repo",
        "git",
    )
    assert infer_project({"cwd": "/plain/directory"}, []) == (
        "outside-project",
        "none",
    )


def test_missing_sessions_directory_is_rejected(tmp_path: Path) -> None:
    try:
        CodexAdapter().collect([("machine", tmp_path)])
    except ValueError as error:
        assert "Missing Codex sessions directory" in str(error)
    else:
        raise AssertionError("Expected a missing sessions directory error")


def test_malformed_and_non_object_records_are_counted(
    tmp_path: Path, rollout_factory
) -> None:
    home = tmp_path / "codex"
    path = rollout_factory(home)
    with path.open("a", encoding="utf-8") as handle:
        handle.write("not-json\n[]\n")

    snapshot = CodexAdapter().collect([("machine", home)])

    assert snapshot.malformed_records == 2
    assert len(snapshot.conversations) == 1


def test_collect_keeps_rollouts_when_state_wal_is_unreadable(
    tmp_path: Path, rollout_factory
) -> None:
    rollout_factory(tmp_path)
    with closing(sqlite3.connect(tmp_path / "source.sqlite")) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE thread_spawn_edges (parent_thread_id)")
        writer.commit()
        (tmp_path / "state_5.sqlite").write_bytes(
            (tmp_path / "source.sqlite").read_bytes()
        )
        (tmp_path / "state_5.sqlite-wal").write_bytes(
            (tmp_path / "source.sqlite-wal").read_bytes()
        )

    snapshot = CodexAdapter().collect([("desktop", tmp_path)])
    assert len(snapshot.conversations) == 1
    assert not snapshot.subagents
    assert snapshot.malformed_records == 1
    assert not (tmp_path / "state_5.sqlite-shm").exists()


def test_subagent_metadata_excludes_agent_paths(
    tmp_path: Path, rollout_factory
) -> None:
    home = tmp_path / "codex"
    rollout_factory(home)
    with closing(sqlite3.connect(home / "state_5.sqlite")) as connection:
        connection.executescript(
            """
            CREATE TABLE thread_spawn_edges (
                parent_thread_id, child_thread_id, status
            );
            CREATE TABLE threads (
                id, created_at_ms, updated_at_ms, agent_nickname,
                agent_role, agent_path, tokens_used
            );
            INSERT INTO thread_spawn_edges VALUES ('parent', 'child', 'done');
            INSERT INTO threads VALUES (
                'child', 1, 2, 'private nickname', 'tester',
                '/private/agent/path', 42
            );
            """
        )
        connection.commit()

    snapshot = CodexAdapter().collect([("desktop", home)])

    assert snapshot.subagents[0]["child_thread_id"] == "child"
    assert snapshot.subagents[0]["tokens_used"] == 42
    assert snapshot.subagents[0]["status"] == "completed"
    assert snapshot.subagents[0]["agent_role"] == "test"
    assert "agent_nickname" not in snapshot.subagents[0]
    assert "private nickname" not in str(snapshot.to_dict())
    assert "agent_path" not in snapshot.subagents[0]
    assert "/private/agent/path" not in str(snapshot.to_dict())


def test_subagent_dimensions_and_rollout_source_discard_arbitrary_values(
    tmp_path: Path, rollout_factory
) -> None:
    canary = "PRIVACY_CANARY_DO_NOT_PERSIST"
    home = tmp_path / "codex"
    rollout = rollout_factory(home)
    events = [
        json.loads(line) for line in rollout.read_text(encoding="utf-8").splitlines()
    ]
    events[0]["payload"]["source"] = canary
    rollout.write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )
    with closing(sqlite3.connect(home / "state_5.sqlite")) as connection:
        connection.executescript(
            f"""
            CREATE TABLE thread_spawn_edges (
                parent_thread_id, child_thread_id, status
            );
            CREATE TABLE threads (
                id, created_at_ms, updated_at_ms, agent_nickname,
                agent_role, agent_path, tokens_used
            );
            INSERT INTO thread_spawn_edges VALUES ('parent', 'child', '{canary}');
            INSERT INTO threads VALUES (
                'child', 1, 2, '{canary}', '{canary}', '{canary}', 42
            );
            """
        )
        connection.commit()

    snapshot = CodexAdapter().collect([("desktop", home)])

    assert snapshot.conversations[0]["source"] == "local-jsonl"
    assert snapshot.subagents[0]["status"] == "unknown"
    assert snapshot.subagents[0]["agent_role"] == "other"
    assert canary not in str(snapshot.to_dict())


def test_work_items_normalize_failures_and_reject_arbitrary_dimensions(
    tmp_path: Path, rollout_factory
) -> None:
    home = tmp_path / "codex"
    path = rollout_factory(home)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            '{"timestamp":"2026-08-25T10:00:06Z","type":"event_msg",'
            '"payload":{"type":"item_completed","turn_id":"turn-1",'
            '"started_at_ms":3000,"completed_at_ms":2500,"item":{'
            '"type":"McpToolCall","tool":"secret value with spaces",'
            '"status":"completed","error":{"secret":"privacy canary"}}}}\n'
        )
        handle.write(
            '{"timestamp":"2026-08-25T10:00:07Z","type":"turn_context",'
            '"payload":{"turn_id":"turn-1","model":"privacy canary",'
            '"effort":"privacy canary","collaboration_mode":{'
            '"mode":"privacy canary","settings":{"secret":"privacy canary"}}}}\n'
        )
        handle.write(
            '{"timestamp":"2026-08-25T10:00:08Z","type":"event_msg",'
            '"payload":{"type":"token_count","info":{'
            '"model_context_window":Infinity,"last_token_usage":{'
            '"input_tokens":Infinity,"cached_input_tokens":-1,'
            '"output_tokens":"privacy canary","total_tokens":Infinity}}}}\n'
        )

    snapshot = CodexAdapter().collect([("machine", home)])

    failed = snapshot.work_items[-1]
    assert failed["kind"] == "mcp-tool"
    assert failed["tool_name"] is None
    assert failed["duration_ms"] == 0
    assert failed["status"] == "failed"
    assert snapshot.turn_settings[0]["model"] == "gpt-5.6"
    assert snapshot.turn_settings[0]["effort"] == "medium"
    assert snapshot.model_calls[-1]["total_tokens"] == 0
    assert len(snapshot.context_samples) == 1
    assert "privacy canary" not in str(snapshot.to_dict())


def test_numeric_and_work_status_normalizers_are_bounded() -> None:
    assert _integer_or_none(True) is None
    assert _integer_or_none(float("inf")) is None
    assert _integer_or_none(MAX_BIGINT + 1) is None
    assert _work_item_status({"status": "running"}) == "in-progress"
    assert _work_item_status({"status": "unexpected"}) == "unknown"
    assert _work_item_status({"success": False}) == "failed"


def test_rejects_naive_or_non_string_timestamps() -> None:
    assert parse_timestamp("2026-08-25T10:00:00") is None
    assert parse_timestamp({"value": "2026-08-25T10:00:00Z"}) is None


def test_malformed_session_metadata_uses_content_identity(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    path = home / "sessions" / "PRIVATE_FILENAME_CANARY.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"type":"session_meta","payload":[]}\n'
        '{"timestamp":42,"type":"event_msg","payload":{"type":"other"}}\n',
        encoding="utf-8",
    )

    snapshot = CodexAdapter().collect([("machine", home)])

    assert snapshot.malformed_records == 1
    assert snapshot.conversations[0]["external_id"].startswith("content-")
    assert "PRIVATE_FILENAME_CANARY" not in str(snapshot.to_dict())


def test_first_valid_session_identity_is_stable_across_metadata(
    tmp_path: Path, rollout_factory
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    rollout_factory(first)
    path = rollout_factory(second, extra_event=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"type":"session_meta","payload":{"id":"later-identity"}}\n')

    snapshot = CodexAdapter().collect([("first", first), ("second", second)])

    assert snapshot.duplicate_conversations == 1
    assert len(snapshot.conversations) == 1
    assert snapshot.conversations[0]["external_id"] == "conversation-1"


def test_inconsistent_usage_and_partial_relations_stay_valid(
    tmp_path: Path, rollout_factory
) -> None:
    home = tmp_path / "codex"
    path = rollout_factory(home)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            '{"timestamp":"2026-08-25T10:00:09Z","type":"turn_context",'
            '"payload":{"turn_id":"missing-turn","model":"gpt-5.6"}}\n'
            '{"timestamp":"2026-08-25T10:00:10Z","type":"compacted",'
            '"payload":{}}\n'
            '{"timestamp":"2026-08-25T10:00:11Z","type":"event_msg",'
            '"payload":{"type":"item_completed","turn_id":"missing-turn",'
            '"item":{"type":"CommandExecution"}}}\n'
            '{"timestamp":"2026-08-25T10:00:12Z","type":"event_msg",'
            '"payload":{"type":"token_count","info":{"last_token_usage":{'
            '"input_tokens":1,"cached_input_tokens":3,'
            '"cache_write_input_tokens":4,"output_tokens":1,'
            '"reasoning_output_tokens":2,"total_tokens":100}}}}\n'
        )

    snapshot = CodexAdapter().collect([("machine", home)])
    Snapshot.from_dict(snapshot.to_dict())

    assert snapshot.compaction_events[-1]["turn_id"] is None
    assert snapshot.work_items[-1]["turn_id"] is None
    call = snapshot.model_calls[-1]
    assert call["input_tokens"] == 7
    assert call["output_tokens"] == 2
    assert call["unattributed_tokens"] == 91
    assert call["total_tokens"] == 100


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("done", "completed"),
        ("error", "failed"),
        ("cancelled", "aborted"),
        ("in_progress", "in-progress"),
        ("privacy-canary", "unknown"),
        (None, "unknown"),
    ],
)
def test_subagent_status_normalizer_is_closed(value: object, expected: str) -> None:
    assert _subagent_status(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("worker", "worker"),
        ("explorer", "research"),
        ("reviewer", "review"),
        ("tester", "test"),
        ("planner", "planning"),
        ("privacy-canary", "other"),
        ("", "unspecified"),
        (None, "unspecified"),
    ],
)
def test_agent_role_normalizer_is_closed(value: object, expected: str) -> None:
    assert _agent_role(value) == expected
