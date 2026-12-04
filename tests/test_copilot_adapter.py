from __future__ import annotations

import json
import os
import zlib
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from storage_helpers import read_table
from typer.testing import CliRunner

from cli_consumption import cli
from cli_consumption.adapters import copilot
from cli_consumption.adapters.copilot import CopilotAdapter, _counter, _label
from cli_consumption.dashboard import generate_dashboard
from cli_consumption.exporting import export_csv
from cli_consumption.models import SnapshotValidationError
from cli_consumption.storage import (
    TABLES,
    create_database_engine,
    ingest_snapshot,
)

CANARY = "copilot privacy canary secret"


def _event(
    event_id: str,
    event_type: str,
    timestamp: str,
    data: dict[str, Any],
    **values: Any,
) -> dict[str, Any]:
    return {
        "id": event_id,
        "timestamp": timestamp,
        "parentId": None,
        "type": event_type,
        "data": data,
        **values,
    }


def session(home: Path, *, extra: bool = False) -> Path:
    events = [
        _event(
            "start-1",
            "session.start",
            "2026-08-27T10:00:00Z",
            {
                "sessionId": "copilot-session-1",
                "version": 1,
                "producer": "copilot-agent",
                "copilotVersion": "1.0.80",
                "startTime": "2026-08-27T10:00:00Z",
                "selectedModel": "gpt-5.4",
                "reasoningEffort": "high",
                "context": {
                    "cwd": f"/srv/work/acme/{CANARY}",
                    "repository": CANARY,
                    "branch": CANARY,
                },
            },
        ),
        _event(
            "prompt-1",
            "user.message",
            "2026-08-27T10:00:01Z",
            {
                "messageId": "message-1",
                "content": CANARY,
                "transformedContent": CANARY,
                "attachments": [{"path": CANARY}],
            },
        ),
        _event(
            "turn-start-1",
            "assistant.turn_start",
            "2026-08-27T10:00:02Z",
            {"turnId": "0", "model": "gpt-5.4"},
        ),
        _event(
            "assistant-1",
            "assistant.message",
            "2026-08-27T10:00:03Z",
            {
                "messageId": "message-2",
                "model": "gpt-5.4",
                "content": CANARY,
                "reasoningText": CANARY,
                "toolRequests": [{"arguments": {"secret": CANARY}}],
            },
        ),
        _event(
            "tool-1",
            "tool.execution_start",
            "2026-08-27T10:00:04Z",
            {
                "toolCallId": "call-1",
                "toolName": "read_file",
                "arguments": {"path": CANARY, "secret": CANARY},
            },
        ),
        _event(
            "tool-result-1",
            "tool.execution_complete",
            "2026-08-27T10:00:05Z",
            {
                "toolCallId": "call-1",
                "success": False,
                "result": {"content": CANARY},
                "error": {"message": CANARY},
            },
        ),
        _event(
            "turn-end-1",
            "assistant.turn_end",
            "2026-08-27T10:00:06Z",
            {"turnId": "0"},
        ),
        _event(
            "prompt-2",
            "user.message",
            "2026-08-27T10:00:07Z",
            {"messageId": "message-3", "content": CANARY},
        ),
        _event(
            "assistant-2",
            "assistant.message",
            "2026-08-27T10:00:08Z",
            {
                "messageId": "message-4",
                "model": "claude-sonnet-4.6",
                "content": CANARY,
            },
        ),
        _event(
            "subagent-tool",
            "tool.execution_start",
            "2026-08-27T10:00:08.500Z",
            {
                "toolCallId": "secret-call",
                "toolName": CANARY,
                "arguments": {"secret": CANARY},
            },
            agentId="subagent-secret",
        ),
        _event(
            "compact-1",
            "session.compaction_complete",
            "2026-08-27T10:00:09Z",
            {
                "success": True,
                "summaryContent": CANARY,
                "customInstructions": CANARY,
                "checkpointPath": CANARY,
            },
        ),
        _event(
            "turn-end-2",
            "assistant.turn_end",
            "2026-08-27T10:00:10Z",
            {"turnId": "1"},
        ),
        _event(
            "shutdown-old",
            "session.shutdown",
            "2026-08-27T10:00:11Z",
            {
                "shutdownType": "routine",
                "errorReason": CANARY,
                "modelMetrics": {
                    "gpt-5.4": {
                        "requests": {"count": 1, "cost": 99},
                        "usage": {
                            "inputTokens": 999,
                            "outputTokens": 999,
                            "cacheReadTokens": 0,
                            "cacheWriteTokens": 0,
                        },
                    }
                },
                "codeChanges": {"files": [CANARY]},
            },
        ),
        _event(
            "shutdown-latest",
            "session.shutdown",
            "2026-08-27T10:00:12Z",
            {
                "shutdownType": "routine",
                "totalPremiumRequests": 2,
                "totalNanoAiu": 123456,
                "modelMetrics": {
                    "gpt-5.4": {
                        "requests": {"count": 2, "cost": 1},
                        "usage": {
                            "inputTokens": 100,
                            "outputTokens": 20,
                            "cacheReadTokens": 40,
                            "cacheWriteTokens": 10,
                            "reasoningTokens": 5,
                        },
                        "tokenDetails": {"secret": {"value": CANARY}},
                    },
                    "claude-sonnet-4.6": {
                        "requests": {"count": 1, "cost": 1},
                        "usage": {
                            "inputTokens": 50,
                            "outputTokens": 10,
                            "cacheReadTokens": 30,
                            "cacheWriteTokens": 0,
                        },
                    },
                },
                "codeChanges": {"files": [CANARY]},
            },
        ),
    ]
    if extra:
        events.append(
            _event(
                "title-1",
                "session.title_changed",
                "2026-08-27T10:00:13Z",
                {"title": CANARY},
            )
        )
    path = home / "session-state" / "copilot-session-1" / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )
    return path


def test_collects_turns_aggregate_usage_tools_and_compactions(tmp_path: Path) -> None:
    home = tmp_path / "copilot"
    session(home)

    snapshot = CopilotAdapter().collect(
        [("laptop", home)], [("acme", "/srv/work/acme")]
    )

    conversation = snapshot.conversations[0]
    assert conversation["id"] == "copilot:copilot-session-1"
    assert conversation["project"] == "acme"
    assert conversation["project_source"] == "mapping"
    assert conversation["models"] == ["claude-sonnet-4.6", "gpt-5.4"]
    assert conversation["iterations"] == 2
    assert conversation["model_calls"] == 2
    assert conversation["tool_calls"] == 1
    assert conversation["compactions"] == 1
    assert conversation["input_tokens"] == 150
    assert conversation["uncached_input_tokens"] == 70
    assert conversation["cached_input_tokens"] == 70
    assert conversation["cache_write_input_tokens"] == 10
    assert conversation["output_tokens"] == 30
    assert conversation["reasoning_output_tokens"] == 5
    assert conversation["visible_output_tokens"] == 25
    assert conversation["total_tokens"] == 180
    assert [turn["status"] for turn in snapshot.turns] == [
        "completed",
        "completed",
    ]
    assert all(turn["model_calls"] == 0 for turn in snapshot.turns)
    assert all(call["turn_id"] is None for call in snapshot.model_calls)
    assert snapshot.tool_calls[0]["tool_name"] == "read_file"
    assert snapshot.compaction_events[0]["turn_id"] == (
        "copilot:copilot-session-1:prompt-2"
    )
    assert [setting["model"] for setting in snapshot.turn_settings] == [
        "gpt-5.4",
        "claude-sonnet-4.6",
    ]
    assert all(setting["effort"] == "high" for setting in snapshot.turn_settings)
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_deduplicates_and_tolerates_malformed_or_partial_sessions(
    tmp_path: Path,
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    session(first)
    path = session(second, extra=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write("not-json\n[]\n")
        handle.write(json.dumps({"type": "user.message", "data": CANARY}) + "\n")

    snapshot = CopilotAdapter().collect([("desktop", first), ("laptop", second)])

    assert snapshot.duplicate_conversations == 1
    assert snapshot.malformed_records == 3
    assert snapshot.conversations[0]["source_machine"] == "laptop"
    assert CANARY not in json.dumps(snapshot.to_dict())
    assert (
        snapshot.to_dict()
        == CopilotAdapter().collect([("desktop", first), ("laptop", second)]).to_dict()
    )

    minimal = tmp_path / "minimal"
    minimal_path = minimal / "session-state" / "minimal-session" / "events.jsonl"
    minimal_path.parent.mkdir(parents=True)
    minimal_path.write_text(
        json.dumps(
            _event(
                "minimal-start",
                "session.start",
                "2026-08-27T11:00:00Z",
                {
                    "sessionId": "minimal-session",
                    "version": 1,
                    "producer": "copilot-agent",
                    "copilotVersion": "1.0.80",
                    "startTime": "2026-08-27T11:00:00Z",
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )
    partial = CopilotAdapter().collect([("machine", minimal)])
    assert partial.conversations[0]["model_calls"] == 0
    assert partial.conversations[0]["input_tokens"] == 0

    with pytest.raises(
        ValueError, match="Missing GitHub Copilot CLI session-state directory"
    ):
        CopilotAdapter().collect([("machine", tmp_path / "missing")])


@pytest.mark.parametrize(
    ("start_checkpoint", "link_id", "expected_id"),
    [
        (False, "linked-session", "started-session"),
        (True, "linked-session", "linked-session"),
        (True, {"invalid": CANARY}, "started-session"),
    ],
)
def test_split_journal_session_id_precedence(
    tmp_path: Path, start_checkpoint: bool, link_id: object, expected_id: str
) -> None:
    path = tmp_path / "session-state" / "directory-id" / "events.jsonl"
    path.parent.mkdir(parents=True)
    timestamp = "2026-12-01T10:00:00Z"
    events = [
        _event("bad-link", "session.journal_link", timestamp, {"sessionId": CANARY}),
        _event(
            "link",
            "session.journal_link",
            timestamp,
            {"sessionId": link_id, "previousFile": [CANARY], "version": 1},
        ),
        {"type": "session.journal_link", "data": CANARY},
        _event(
            "start",
            "session.start",
            timestamp,
            {"sessionId": "started-session"},
            checkpoint=start_checkpoint,
        ),
        _event("false", "user.message", timestamp, {}, checkpoint=False),
        _event("string", "user.message", timestamp, {}, checkpoint="true"),
        _event("number", "user.message", timestamp, {}, checkpoint=1),
        {"checkpoint": True, "data": CANARY},
    ]
    path.write_text("".join(json.dumps(event) + "\n" for event in events))

    snapshot = CopilotAdapter().collect([("machine", tmp_path)])

    assert snapshot.conversations[0]["id"] == f"copilot:{expected_id}"
    assert [turn["external_id"] for turn in snapshot.turns] == [
        "false",
        "string",
        "number",
    ]
    assert snapshot.malformed_records == 3
    assert CANARY not in json.dumps(snapshot.to_dict())


@pytest.mark.parametrize("value", [10**309, -(10**309)])
def test_huge_json_integer_token_preserves_qualified_overflow(
    tmp_path: Path, value: int
) -> None:
    home = tmp_path / "copilot"
    path = session(home)
    events = [json.loads(line) for line in path.read_text().splitlines()]
    latest = next(event for event in events if event["id"] == "shutdown-latest")
    latest["data"]["modelMetrics"]["gpt-5.4"]["usage"]["inputTokens"] = value
    path.write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )

    with pytest.raises(OverflowError) as error:
        CopilotAdapter().collect([("machine", home)])

    assert CANARY not in str(error.value)
    assert str(value) not in str(error.value)


def test_private_copilot_helpers_keep_their_qualified_boundaries() -> None:
    assert _counter(False) == 0
    assert _counter(-1) == 0
    assert _counter(float("nan")) == 0
    assert _counter(float("inf")) == 0
    assert _counter(1.9) == 1
    with pytest.raises(OverflowError):
        _counter(10**309)
    label_without_limit: Any = _label
    with pytest.raises(TypeError):
        label_without_limit("model-without-explicit-limit")


def test_privacy_canary_is_absent_and_ingestion_is_idempotent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    home = tmp_path / "copilot"
    path = session(home)
    start, *current = [json.loads(line) for line in path.read_text().splitlines()]
    archive_path = path.with_name("events.1.jsonl")
    archive_path.write_text(json.dumps(start) + "\n")
    old_timestamp = "2026-08-26T10:00:00Z"
    replay = [
        _event(
            "old-user",
            "user.message",
            old_timestamp,
            {"content": CANARY},
            checkpoint=True,
        ),
        _event(
            "old-tool",
            "tool.execution_start",
            old_timestamp,
            {"toolName": "old_tool"},
            checkpoint=True,
        ),
        _event(
            "old-compact",
            "session.compaction_complete",
            old_timestamp,
            {"success": True},
            checkpoint=True,
        ),
    ]
    link = _event(
        "link",
        "session.journal_link",
        old_timestamp,
        {
            "sessionId": "copilot-session-1",
            "previousFile": archive_path.name,
            "version": 1,
        },
    )
    replayed_shutdown = _event(
        "old-shutdown",
        "session.shutdown",
        old_timestamp,
        {"modelMetrics": {"old-model": {"usage": {"inputTokens": 999}}}},
        checkpoint=True,
    )
    path.write_text(
        "".join(
            json.dumps(event) + "\n"
            for event in [*replay, link, *current, replayed_shutdown]
        )
    )
    snapshot = CopilotAdapter().collect([("machine", home)])
    conversation = snapshot.conversations[0]
    assert conversation["id"] == "copilot:copilot-session-1"
    assert conversation["started_at"] == start["timestamp"]
    assert conversation["event_count"] == len(current) + 1
    assert conversation["iterations"] == 2
    assert conversation["tool_calls"] == 1
    assert conversation["compactions"] == 1
    assert conversation["total_tokens"] == 180
    assert snapshot.malformed_records == 0
    assert CopilotAdapter().collect([("machine", home)]).to_dict() == snapshot.to_dict()
    assert CANARY not in json.dumps(snapshot.to_dict())
    assert archive_path.name not in json.dumps(snapshot.to_dict())
    assert CANARY not in caplog.text

    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        first = ingest_snapshot(engine, snapshot)
        second = ingest_snapshot(engine, snapshot)
        assert (first.written, first.skipped) == (1, 0)
        assert (second.written, second.skipped) == (0, 1)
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


@pytest.mark.parametrize("reverse", [False, True])
def test_shorter_oversize_copy_does_not_preempt_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reverse: bool
) -> None:
    shorter, longer = tmp_path / "shorter", tmp_path / "longer"
    session(shorter)
    path = session(longer)
    events = [json.loads(line) for line in path.read_text().splitlines()]
    events = [
        events[0],
        *(
            _event(str(index), "session.title_changed", "2026-08-27T10:00:13Z", {})
            for index in range(len(events))
        ),
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in events))
    sources = [("shorter", shorter), ("longer", longer)]
    if reverse:
        sources.reverse()
    monkeypatch.setattr("cli_consumption.models.MAX_SNAPSHOT_RECORDS", 1)
    actual = CopilotAdapter().collect(sources)
    assert actual.duplicate_conversations == 1
    assert actual.conversations[0]["source_machine"] == "longer"


def _write_events(path: Path, events: list[dict[str, Any]]) -> None:
    path.write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )


def _link(previous_file: object, *, owner: str = "copilot-session-1") -> dict[str, Any]:
    return _event(
        f"link-{previous_file}",
        "session.journal_link",
        "2026-08-27T10:00:00Z",
        {"version": 1, "sessionId": owner, "previousFile": previous_file},
    )


def _split_session(
    home: Path, *cuts: int
) -> tuple[Path, list[tuple[Path, list[dict[str, Any]]]]]:
    path = session(home)
    events = [json.loads(line) for line in path.read_text().splitlines()]
    bounds = (0, *cuts, len(events))
    journals = []
    for index, (start, end) in enumerate(pairwise(bounds)):
        records = events[start:end]
        if index:
            previous_file = f"events.{index}.jsonl"
            # Replay a user event, plus repeat an original at a fragment boundary.
            records = [
                _link(previous_file),
                dict(events[1], checkpoint=True),
                events[start - 1],
                *records,
            ]
        journal_path = (
            path.with_name(f"events.{index + 1}.jsonl") if index < len(cuts) else path
        )
        journals.append((journal_path, records))
    return path, journals


@pytest.mark.parametrize("cuts", [(), (5,), (3, 5, 9, 12)])
def test_split_chain_restores_complete_conversation_in_journal_order(
    tmp_path: Path, cuts: tuple[int, ...]
) -> None:
    path, journals = _split_session(tmp_path, *cuts)
    adapter = CopilotAdapter()
    expected = adapter.collect([("machine", tmp_path)]).to_dict()
    for journal, records in reversed(journals):
        _write_events(journal, records)
    actual = adapter.collect([("machine", tmp_path)]).to_dict()
    assert actual["conversations"][0].pop("content_hash")
    expected["conversations"][0].pop("content_hash")
    assert actual == expected
    assert path.is_file()


@pytest.mark.parametrize("incremental", [False, True])
def test_archive_collected_alone_converges_with_complete_chain(
    tmp_path: Path,
    incremental: bool,
) -> None:
    home = tmp_path / "source"
    path, (archive, current) = _split_session(home, 13)
    _write_events(*archive)
    path.unlink()

    database = tmp_path / "usage.sqlite"
    args = [
        "collect",
        "--provider",
        "copilot",
        "--source",
        f"machine={home}",
        "--database",
        str(database),
        "--json",
        "--cache-stats",
    ]
    args += ["--incremental"] if incremental else ["--no-incremental"]
    runner = CliRunner()
    first = runner.invoke(cli.app, args)
    assert first.exit_code == 0, first.output
    assert json.loads(first.stdout).get("incremental", False) is incremental
    engine = create_database_engine(database)
    try:
        [row] = read_table(engine, "conversations")
        assert row["id"] == "copilot:copilot-session-1"
        assert row["total_tokens"] == 1998
        assert row["normalization_version"] == 2

        _write_events(*current)
        second = runner.invoke(cli.app, args)
        assert second.exit_code == 0, second.output
        [complete] = read_table(engine, "conversations")
        assert complete["id"] == row["id"]
        assert complete["iterations"] == 2
        assert complete["total_tokens"] == 180
        assert len(read_table(engine, "model_calls")) == 2
        assert len(read_table(engine, "tool_calls")) == 1

        third = runner.invoke(cli.app, args)
        assert third.exit_code == 0, third.output
        assert json.loads(third.stdout)["ingestions"][0]["skipped"] == 1
        assert "Reused 1" in third.stderr
        assert read_table(engine, "conversations") == [complete]

        # A same-size edit in an older archive leaves the active journal untouched.
        original = archive[0].read_bytes()
        updated = original.replace(b"read_file", b"list_file")
        assert len(original) == len(updated) and original != updated
        archive_stat = archive[0].stat()
        archive[0].write_bytes(updated)
        os.utime(archive[0], ns=(archive_stat.st_atime_ns, archive_stat.st_mtime_ns))
        fourth = runner.invoke(cli.app, args)
        assert fourth.exit_code == 0, fourth.output
        assert "Reused 0" in fourth.stderr
        assert (
            CopilotAdapter().collect([("machine", home)]).tool_calls[0]["tool_name"]
            == "list_file"
        )
        with engine.connect() as connection:
            payloads = (
                connection.exec_driver_sql(
                    "SELECT payload FROM file_parse_cache WHERE length(payload) > 0"
                )
                .scalars()
                .all()
            )
        assert payloads
        for payload in payloads:
            decoded = zlib.decompress(payload).decode()
            assert str(home) not in decoded
            assert archive[0].name not in decoded
            assert CANARY not in decoded
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "unsafe",
    [
        f"../{CANARY}/events.1.jsonl",
        "/events.1.jsonl",
        "C:\\events.1.jsonl",
        "events.1.jsonl/../events.2.jsonl",
        "events.1.jsonl\0",
        {"path": CANARY},
        "workspace.yaml",
        "events.jsonl",
    ],
)
def test_invalid_link_is_counted_without_opening_target(
    tmp_path: Path,
    unsafe: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, (_, (head, records)) = _split_session(tmp_path, 5)
    assert head == path
    records[0] = _link(unsafe)
    _write_events(path, records)
    real_reader = copilot.iter_bounded_jsonl_bytes

    def read_head(candidate: Path, *args, **kwargs):
        assert candidate == path
        return real_reader(candidate, *args, **kwargs)

    monkeypatch.setattr(copilot, "iter_bounded_jsonl_bytes", read_head)
    result = CopilotAdapter().collect([("machine", tmp_path)])
    assert result.malformed_records == 1
    assert result.conversations[0]["id"] == "copilot:copilot-session-1"
    assert CANARY not in json.dumps(result.to_dict())


@pytest.mark.parametrize("case", ["missing", "cycle", "limit", "foreign", "symlink"])
def test_chain_stops_at_bad_or_unavailable_predecessor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    home = tmp_path / "source"
    path, (oldest, middle, head) = _split_session(home, 3, 5)
    _write_events(*head)
    if case == "cycle":
        middle[1].insert(0, _link(middle[0].name))
        middle[1].pop(1)
    if case == "limit":
        monkeypatch.setattr(copilot, "_MAX_JOURNAL_FILES", 2)
    if case == "foreign":
        oldest[1][0]["data"]["sessionId"] = "unrelated-session"
    if case != "missing":
        _write_events(*oldest)
    if case == "symlink":
        external = tmp_path / "events.2.jsonl"
        _write_events(external, middle[1])
        try:
            middle[0].symlink_to(external)
        except OSError:
            pytest.skip("symlinks are unavailable")
    else:
        _write_events(*middle)
    result = CopilotAdapter().collect([("machine", home)])
    assert result.malformed_records == 1
    assert result.conversations[0]["id"] == "copilot:copilot-session-1"
    assert result.conversations[0]["total_tokens"] == 180
    assert result.conversations[0]["started_at"] > oldest[1][0]["timestamp"]
    assert CANARY not in json.dumps(result.to_dict())
    assert path.name not in json.dumps(result.to_dict())


def test_rejects_symlinked_session_directory_and_deep_json(tmp_path: Path) -> None:
    path = session(tmp_path / "outside")
    sessions = tmp_path / "source" / "session-state"
    sessions.mkdir(parents=True)
    try:
        (sessions / "linked").symlink_to(path.parent, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable")
    allowed = session(tmp_path / "source")
    with allowed.open("a", encoding="utf-8") as handle:
        handle.write("[" * 2_000 + json.dumps(CANARY) + "]" * 2_000 + "\n")

    result = CopilotAdapter().collect([("machine", tmp_path / "source")])
    assert len(result.conversations) == 1
    assert result.duplicate_conversations == 0
    assert result.malformed_records >= 1
    assert CANARY not in json.dumps(result.to_dict())


def test_subagent_starts_do_not_override_the_journal_owner(tmp_path: Path) -> None:
    _, (archive, current) = _split_session(tmp_path, 5)
    head, records = current
    timestamp = records[0]["timestamp"]
    child_start = _event(
        "child-start",
        "session.start",
        timestamp,
        {"sessionId": "unrelated-child"},
        agentId="child-agent",
    )
    _write_events(*archive)
    _write_events(head, [child_start, dict(child_start, checkpoint=True), *records])

    snapshot = CopilotAdapter().collect([("machine", tmp_path)])
    assert snapshot.malformed_records == 0
    [conversation] = snapshot.conversations
    assert conversation["id"] == "copilot:copilot-session-1"
    assert conversation["iterations"] == 2
    assert conversation["total_tokens"] == 180
    assert "unrelated-child" not in json.dumps(snapshot.to_dict())


def test_collection_checks_selected_record_limit_before_reading_more_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(6):
        path = tmp_path / "session-state" / str(index) / "events.jsonl"
        path.parent.mkdir(parents=True)
        _write_events(
            path,
            [
                _event(
                    str(index),
                    "session.start",
                    "2026-08-27T10:00:00Z",
                    {"sessionId": f"session-{index}"},
                ),
            ],
        )
    monkeypatch.setattr("cli_consumption.models.MAX_SNAPSHOT_RECORDS", 2)
    opened = []
    real_reader = copilot.iter_bounded_jsonl_bytes

    def track_read(path: Path, *args, **kwargs):
        opened.append(path.parent.name)
        return real_reader(path, *args, **kwargs)

    monkeypatch.setattr(copilot, "iter_bounded_jsonl_bytes", track_read)
    adapter = CopilotAdapter()
    with pytest.raises(SnapshotValidationError, match="snapshot_too_large"):
        adapter.collect([("machine", tmp_path)])
    assert opened == ["0", "1", "2"]

    batches = list(adapter.collect_incrementally([("machine", tmp_path)]))
    rows = [row for batch in batches for row in batch.snapshot.conversations]
    assert [row["external_id"] for row in rows] == [
        f"session-{index}" for index in range(6)
    ]
    assert all(len(batch.snapshot.conversations) <= 2 for batch in batches)
