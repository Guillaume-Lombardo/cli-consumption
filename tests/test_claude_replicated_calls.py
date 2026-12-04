"""Claude Code resumed and forked transcripts count each response once (ADR 0010).

Claude Code copies earlier responses into the transcript of a resumed or forked
session with the same ``message.id``, ``requestId``, and timestamp. Every copy is
stored, and reporting counts one call per replicated-call key.
"""

from __future__ import annotations

import csv
import itertools
import json
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from sqlalchemy import create_engine, insert, text, update
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.schema import CreateSchema, DropSchema
from storage_helpers import read_table
from typer.testing import CliRunner

from cli_consumption.adapters import claude as claude_module
from cli_consumption.adapters.claude import ClaudeAdapter
from cli_consumption.cli import app
from cli_consumption.dashboard import (
    _dashboard_payload,
    build_dashboard_dataset,
    generate_dashboard,
)
from cli_consumption.exporting import export_csv
from cli_consumption.models import MAX_BIGINT, Snapshot, SnapshotValidationError
from cli_consumption.reporting import iter_report_rows
from cli_consumption.storage import (
    Conversation,
    ModelCall,
    Subagent,
    Turn,
    create_database_engine,
    ingest_snapshot,
)
from cli_consumption.usage_report import UsageQuery, aggregate_usage

CANARY = "privacy canary resumed transcript"
MODEL = "claude-sonnet-4-5"
ADVISOR = "claude-opus-4-1"

# Unique responses and their real total tokens (input + output).
UNIQUE = {
    "msg-1": 101,
    "msg-2": 201,
    "msg-3": 401,
    "msg-4": 801,
    "msg-5": 1601,
    "msg-6": 3201,
}


def _prompt(session: str, number: int, **extra: Any) -> dict[str, Any]:
    return {
        "type": "user",
        "sessionId": session,
        "uuid": f"prompt-{number}",
        "parentUuid": f"response-{number - 1}" if number > 1 else None,
        "isSidechain": False,
        "cwd": "/srv/work/acme/service",
        "timestamp": f"2026-11-01T09:{number:02d}:00Z",
        "message": {"role": "user", "content": CANARY},
        **extra,
    }


def _answer(
    session: str, number: int, *, advisor: int | None = None, **extra: Any
) -> dict[str, Any]:
    usage: dict[str, Any] = {
        "input_tokens": UNIQUE[f"msg-{number}"] - 1,
        "output_tokens": 1,
    }
    if advisor is not None:
        usage["iterations"] = [
            {"type": "message", "input_tokens": 1, "output_tokens": 1},
            {
                "type": "advisor_message",
                "model": ADVISOR,
                "input_tokens": advisor,
                "output_tokens": 0,
            },
        ]
    return {
        "type": "assistant",
        "sessionId": session,
        "uuid": f"response-{number}",
        "parentUuid": f"prompt-{number}",
        "isSidechain": False,
        "requestId": f"req-{number}",
        "timestamp": f"2026-11-01T09:{number:02d}:05Z",
        "message": {
            "id": f"msg-{number}",
            "model": MODEL,
            "stop_reason": "end_turn",
            "usage": usage,
            "content": [{"type": "text", "text": CANARY}],
        },
        **extra,
    }


def _turn(session: str, number: int, **answer: Any) -> list[dict[str, Any]]:
    return [_prompt(session, number), _answer(session, number, **answer)]


def _copy(
    events: list[dict[str, Any]], session: str, forked_from: str | None = None
) -> list[dict[str, Any]]:
    """Copy history into another session as Claude Code does on resume or fork."""
    copied = []
    for event in events:
        item = json.loads(json.dumps(event))
        item["sessionId"] = session
        if forked_from is not None:
            item["forkedFrom"] = {
                "sessionId": forked_from,
                "messageUuid": event["uuid"],
            }
        copied.append(item)
    return copied


def _write(home: Path, session: str, events: list[Any], project: str = "p") -> Path:
    path = home / "projects" / project / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(
            (event if isinstance(event, str) else json.dumps(event)) + "\n"
            for event in events
        ),
        encoding="utf-8",
    )
    return path


def _sessions() -> dict[str, list[dict[str, Any]]]:
    """Original, resume, fork, resume of a resume, and fork of a resume."""
    original = _turn("original", 1) + _turn("original", 2)
    resumed = _copy(original, "resumed") + _turn("resumed", 3)
    return {
        "original": original,
        "resumed": resumed,
        "forked": _copy(original[:2], "forked", "original") + _turn("forked", 4),
        "resumed-again": _copy(resumed, "resumed-again") + _turn("resumed-again", 5),
        "forked-resume": _copy(resumed, "forked-resume", "resumed")
        + _turn("forked-resume", 6),
    }


SCENARIOS = {
    "resume": (("original", "resumed"), ("msg-1", "msg-2", "msg-3")),
    "fork": (("original", "forked"), ("msg-1", "msg-2", "msg-4")),
    "double-resume": (
        ("original", "resumed", "resumed-again"),
        ("msg-1", "msg-2", "msg-3", "msg-5"),
    ),
    "fork-of-resume": (
        ("original", "resumed", "forked-resume"),
        ("msg-1", "msg-2", "msg-3", "msg-6"),
    ),
    "all": (tuple(_sessions()), tuple(UNIQUE)),
}


@contextmanager
def _sqlite(tmp_path: Path) -> Iterator[Engine]:
    engine = create_database_engine(tmp_path / f"{uuid.uuid4().hex}.sqlite")
    try:
        yield engine
    finally:
        engine.dispose()


@contextmanager
def _postgresql(_tmp_path: Path) -> Iterator[Engine]:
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


@pytest.fixture(params=["sqlite", "postgresql"])
def database(request: pytest.FixtureRequest, tmp_path: Path):
    factory = _sqlite if request.param == "sqlite" else _postgresql

    @contextmanager
    def create() -> Iterator[Engine]:
        with factory(tmp_path) as engine:
            yield engine

    return create


def _home(tmp_path: Path, sessions: tuple[str, ...], name: str = "claude") -> Path:
    home = tmp_path / name
    available = _sessions()
    for session in sessions:
        _write(home, session, available[session])
    return home


def _report_total(engine: Engine) -> tuple[int, int]:
    totals = aggregate_usage(engine, UsageQuery()).totals
    assert totals.tokens is not None
    return totals.tokens.total, totals.calls


def _expected(messages: tuple[str, ...]) -> int:
    return sum(UNIQUE[message] for message in messages)


def _surface_totals(engine: Engine) -> dict[str, int]:
    """Totals of every reporting surface that exposes token counters."""
    payload = _dashboard_payload(engine)
    report_tokens, report_calls = _report_total(engine)
    return {
        "report": report_tokens,
        "report_calls": report_calls,
        "dashboard_calls": sum(row["total_tokens"] for row in payload["modelCalls"]),
        "dashboard_call_count": len(payload["modelCalls"]),
        "conversations": sum(row["total_tokens"] for row in payload["conversations"]),
        "conversation_calls": sum(
            row["modelCalls"] for row in payload["conversations"]
        ),
        "turns": sum(row["total_tokens"] for row in payload["turns"]),
        "turn_calls": sum(row["modelCalls"] for row in payload["turns"]),
    }


def _assert_counted_once(engine: Engine, messages: tuple[str, ...]) -> None:
    expected = _expected(messages)
    assert _surface_totals(engine) == {
        "report": expected,
        "report_calls": len(messages),
        "dashboard_calls": expected,
        "dashboard_call_count": len(messages),
        "conversations": expected,
        "conversation_calls": len(messages),
        "turns": expected,
        "turn_calls": len(messages),
    }


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_resumed_and_forked_copies_are_counted_once(
    tmp_path: Path, database, scenario: str
) -> None:
    sessions, messages = SCENARIOS[scenario]
    snapshot = ClaudeAdapter().collect([("laptop", _home(tmp_path, sessions))])
    Snapshot.from_dict(snapshot.to_dict())

    with database() as engine:
        ingest_snapshot(engine, snapshot)
        stored = read_table(engine, "model_calls")
        # Every copy is stored unchanged; only reporting deduplicates.
        assert len(stored) > len(messages)
        assert sum(row["total_tokens"] for row in stored) > _expected(messages)
        assert len({row["dedup_key"] for row in stored}) == len(messages)
        _assert_counted_once(engine, messages)


def test_the_earliest_copy_owns_a_response_and_ties_use_the_conversation_id(
    tmp_path: Path, database
) -> None:
    snapshot = ClaudeAdapter().collect(
        [("laptop", _home(tmp_path, ("original", "resumed", "forked")))]
    )
    with database() as engine:
        ingest_snapshot(engine, snapshot)
        with engine.connect() as connection:
            owned = {
                row["id"]
                for row in iter_report_rows(connection, "model_calls")
                if row["conversation_id"] != "claude:forked"
            }
            conversations = {
                row["id"]: (row["model_calls"], row["total_tokens"])
                for row in iter_report_rows(connection, "conversations")
            }
    # Copies keep the original timestamp, so the smallest stable conversation ID
    # owns each shared response: "claude:forked" < "claude:original" < "resumed".
    assert conversations == {
        "claude:forked": (2, UNIQUE["msg-1"] + UNIQUE["msg-4"]),
        "claude:original": (1, UNIQUE["msg-2"]),
        "claude:resumed": (1, UNIQUE["msg-3"]),
    }
    assert owned == {"claude:original:model:2", "claude:resumed:model:3"}


def test_ownership_is_independent_of_collection_order_and_machines(
    tmp_path: Path, database
) -> None:
    """The same copies give the same owners whatever arrives first and where."""
    sessions = ("original", "resumed", "forked-resume")
    snapshots = {
        session: ClaudeAdapter().collect(
            [(f"machine-{session}", _home(tmp_path, (session,), f"home-{session}"))]
        )
        for session in sessions
    }
    results = []
    for order in (sessions, tuple(reversed(sessions))):
        with database() as engine:
            for session in order:
                ingest_snapshot(engine, snapshots[session])
            with engine.connect() as connection:
                results.append(
                    {
                        table: sorted(
                            json.dumps(row, sort_keys=True, default=str)
                            for row in iter_report_rows(connection, table)
                        )
                        for table in ("conversations", "turns", "model_calls")
                    }
                )
            _assert_counted_once(engine, SCENARIOS["fork-of-resume"][1])
    assert results[0] == results[1]


def test_same_session_on_two_machines_and_a_copy_on_a_third(
    tmp_path: Path, database
) -> None:
    first = _home(tmp_path, ("original",), "first")
    second = _home(tmp_path, ("original",), "second")
    third = _home(tmp_path, ("resumed",), "third")
    sources = [("first", first), ("second", second), ("third", third)]
    with database() as engine:
        ingest_snapshot(engine, ClaudeAdapter().collect(sources))
        # One stored copy of the shared session ID, one of the resumed one.
        assert len(read_table(engine, "conversations")) == 2
        _assert_counted_once(engine, SCENARIOS["resume"][1])


def test_batched_collection_and_replays_are_idempotent(
    tmp_path: Path, database
) -> None:
    home = _home(tmp_path, SCENARIOS["all"][0])
    with database() as engine:
        with mock.patch.object(claude_module, "INCREMENTAL_CANDIDATES_PER_BATCH", 1):
            batches = list(ClaudeAdapter().collect_incrementally([("laptop", home)]))
        assert len(batches) > 1
        for batch in batches:
            ingest_snapshot(engine, batch.snapshot)
        stored = read_table(engine, "model_calls")
        _assert_counted_once(engine, SCENARIOS["all"][1])

        # Replaying a full collection and every batch changes nothing.
        ingest_snapshot(engine, ClaudeAdapter().collect([("laptop", home)]))
        for batch in reversed(batches):
            ingest_snapshot(engine, batch.snapshot)
        assert read_table(engine, "model_calls") == stored
        _assert_counted_once(engine, SCENARIOS["all"][1])


def test_copies_survive_deletion_of_the_original_transcript(
    tmp_path: Path, database
) -> None:
    home = _home(tmp_path, ("original", "resumed"))
    with database() as engine:
        ingest_snapshot(engine, ClaudeAdapter().collect([("laptop", home)]))
        (home / "projects" / "p" / "original.jsonl").unlink()
        ingest_snapshot(engine, ClaudeAdapter().collect([("laptop", home)]))
        _assert_counted_once(engine, SCENARIOS["resume"][1])

    # A copy collected without its original still counts its history once.
    with database() as engine:
        ingest_snapshot(engine, ClaudeAdapter().collect([("laptop", home)]))
        _assert_counted_once(engine, SCENARIOS["resume"][1])


def test_a_single_copy_reports_its_stored_counters(tmp_path: Path, database) -> None:
    home = _home(tmp_path, ("original",))
    with database() as engine:
        ingest_snapshot(engine, ClaudeAdapter().collect([("laptop", home)]))
        stored = read_table(engine, "conversations")
        with engine.connect() as connection:
            reported = list(iter_report_rows(connection, "conversations"))
        assert [
            {
                key: value
                for key, value in row.items()
                if key not in {"models_json", "normalization_version"}
            }
            for row in reported
        ] == [
            {
                key: value
                for key, value in row.items()
                if key not in {"models_json", "normalization_version"}
            }
            for row in stored
        ]
        _assert_counted_once(engine, ("msg-1", "msg-2"))


def test_dashboard_subtracts_replica_counters_at_bigint_boundary(
    tmp_path: Path, database
) -> None:
    snapshot = ClaudeAdapter().collect(
        [("laptop", _home(tmp_path, ("original", "resumed")))]
    )
    copied_conversation = "claude:resumed"
    first_copy, second_copy = [
        row
        for row in snapshot.model_calls
        if row["conversation_id"] == copied_conversation
    ][:2]
    copy_turn = first_copy["turn_id"]
    with database() as engine:
        ingest_snapshot(engine, snapshot)
        with engine.begin() as connection:
            # Put both copies in one turn. Their total exceeds BIGINT while
            # their summed input is exactly three tokens below it.
            for call, total, input_tokens in (
                (first_copy, MAX_BIGINT - 2, MAX_BIGINT - 7),
                (second_copy, 3, 4),
            ):
                connection.execute(
                    update(ModelCall)
                    .where(ModelCall.id == call["id"])
                    .values(
                        turn_id=copy_turn, total_tokens=total, input_tokens=input_tokens
                    )
                )
            for table, identifier in (
                (Conversation, copied_conversation),
                (Turn, copy_turn),
            ):
                connection.execute(
                    update(table)
                    .where(table.id == identifier)
                    .values(
                        model_calls=2, total_tokens=MAX_BIGINT, input_tokens=MAX_BIGINT
                    )
                )
            connection.execute(
                insert(Subagent).values(
                    id="overflow-edge",
                    provider="claude",
                    source_machine="laptop",
                    parent_thread_id="original",
                    child_thread_id="resumed",
                    status="completed",
                    agent_role="worker",
                    tokens_used=MAX_BIGINT,
                )
            )

        dataset = build_dashboard_dataset(engine)
        (edge,) = dataset["subagents"]
        assert edge["tokens"] == 0
        (copied,) = (
            row
            for row in dataset["conversations"]
            if row["key"] == edge["childConversationKey"]
        )
        assert (
            copied["total_tokens"],
            copied["input_tokens"],
            copied["modelCalls"],
        ) == (0, 3, 0)
        assert (0, 3, 0) in {
            (row["total_tokens"], row["input_tokens"], row["modelCalls"])
            for row in dataset["turns"]
            if row["conversationKey"] == copied["key"]
        }
        assert [row["total_tokens"] for row in dataset["modelCalls"]] == [101, 201, 401]
        assert CANARY not in json.dumps(dataset)


def test_advisor_iterations_of_a_copied_response_are_deduplicated_separately(
    tmp_path: Path, database
) -> None:
    home = tmp_path / "claude"
    original = _turn("original", 1, advisor=50)
    _write(home, "original", original)
    _write(home, "resumed", _copy(original, "resumed") + _turn("resumed", 3))
    snapshot = ClaudeAdapter().collect([("laptop", home)])
    keys = [call["dedup_key"] for call in snapshot.model_calls]
    # Executor and advisor usage of one response have distinct keys, each shared
    # by the copy of that response.
    assert len(keys) == 5
    assert len(set(keys)) == 3
    with database() as engine:
        ingest_snapshot(engine, snapshot)
        tokens, calls = _report_total(engine)
    assert (tokens, calls) == (UNIQUE["msg-1"] + 50 + UNIQUE["msg-3"], 3)


def test_keys_are_digests_and_raw_identifiers_never_leave_the_adapter(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path, SCENARIOS["all"][0])
    snapshot = ClaudeAdapter().collect([("laptop", home)])
    serialized = json.dumps(snapshot.to_dict())
    for call in snapshot.model_calls:
        assert len(call["dedup_key"]) == 64
        int(call["dedup_key"], 16)
    for raw in (CANARY, "req-1", '"msg-1"', "forkedFrom", "messageUuid"):
        assert raw not in serialized

    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        ingest_snapshot(engine, snapshot)
        keys = {row["dedup_key"] for row in read_table(engine, "model_calls")}
        export_csv(engine, tmp_path / "csv")
        dashboard = tmp_path / "dashboard.html"
        generate_dashboard(engine, dashboard)
    finally:
        engine.dispose()
    exported = "".join(
        path.read_text(encoding="utf-8") for path in (tmp_path / "csv").glob("*.csv")
    )
    with (tmp_path / "csv" / "model_calls.csv").open(encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert "dedup_key" not in rows[0]
    assert sum(int(row["total_tokens"]) for row in rows) == _expected(
        SCENARIOS["all"][1]
    )
    for surface in (exported, dashboard.read_text(encoding="utf-8")):
        assert CANARY not in surface
        assert "req-1" not in surface
        assert not any(key in surface for key in keys)


def test_report_command_matches_the_dashboard(tmp_path: Path) -> None:
    database_path = tmp_path / "usage.sqlite"
    engine = create_database_engine(database_path)
    try:
        ingest_snapshot(
            engine,
            ClaudeAdapter().collect([("laptop", _home(tmp_path, SCENARIOS["all"][0]))]),
        )
        dashboard_total = sum(
            row["total_tokens"] for row in _dashboard_payload(engine)["modelCalls"]
        )
    finally:
        engine.dispose()
    result = CliRunner().invoke(
        app, ["report", "--database", str(database_path), "--json"]
    )
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["totals"]["tokens"]["total"] == dashboard_total
    assert dashboard_total == _expected(SCENARIOS["all"][1])
    assert report["totals"]["calls"] == len(UNIQUE)


def test_malformed_and_unidentified_copies(tmp_path: Path, database) -> None:
    home = tmp_path / "claude"
    original = _turn("original", 1) + _turn("original", 2)
    unidentified = _answer("original", 3)
    unidentified["message"].pop("id")
    unidentified["uuid"] = "unidentified"
    without_request = _answer("original", 4)
    without_request.pop("requestId")
    original += [_prompt("original", 3), unidentified, without_request]
    _write(home, "original", original)
    copy = _copy(original, "resumed")
    # A copy whose request identifier differs is a different response.
    copy[3]["requestId"] = "req-other"
    _write(
        home,
        "resumed",
        ["{not json", "[]", *copy[:2], '{"truncated": ', *copy[2:]],
    )
    snapshot = ClaudeAdapter().collect([("laptop", home)])
    assert snapshot.malformed_records == 3
    by_conversation: dict[str, list[str | None]] = {}
    for call in snapshot.model_calls:
        by_conversation.setdefault(call["conversation_id"], []).append(
            call["dedup_key"]
        )
    original_keys = by_conversation["claude:original"]
    resumed_keys = by_conversation["claude:resumed"]
    # No message ID: no key, so each copy is always counted.
    assert original_keys[2] is None and resumed_keys[2] is None
    # No request ID: both copies still share the message-only key.
    assert original_keys[3] == resumed_keys[3] is not None
    assert original_keys[0] == resumed_keys[0]
    assert original_keys[1] != resumed_keys[1]
    with database() as engine:
        ingest_snapshot(engine, snapshot)
        tokens, calls = _report_total(engine)
    counted = (
        UNIQUE["msg-1"] + 2 * UNIQUE["msg-2"] + 2 * UNIQUE["msg-3"] + UNIQUE["msg-4"]
    )
    assert (tokens, calls) == (counted, 6)


@pytest.mark.parametrize(
    "key",
    ("A" * 64, "a" * 63, "a" * 65, "g" * 64, 7, "", "privacy canary"),
)
def test_invalid_replicated_call_keys_are_rejected(tmp_path: Path, key: Any) -> None:
    snapshot = ClaudeAdapter().collect([("laptop", _home(tmp_path, ("original",)))])
    payload = snapshot.to_dict()
    payload["model_calls"][0]["dedup_key"] = key
    with pytest.raises(SnapshotValidationError, match="invalid_snapshot"):
        Snapshot.from_dict(payload)
    payload["model_calls"][0]["dedup_key"] = "a" * 64
    payload["schema_version"] = 2
    with pytest.raises(SnapshotValidationError, match="invalid_snapshot"):
        Snapshot.from_dict(payload)


def test_an_identical_recollection_fills_keys_left_null_by_an_older_release(
    tmp_path: Path, database
) -> None:
    home = _home(tmp_path, ("original", "resumed"))
    snapshot = ClaudeAdapter().collect([("laptop", home)])
    legacy = snapshot.to_dict()
    legacy["schema_version"] = 2
    for call in legacy["model_calls"]:
        call.pop("dedup_key")
    with database() as engine:
        ingest_snapshot(engine, Snapshot.from_dict(legacy))
        # Without keys every stored copy is counted, as before this release.
        assert (
            _report_total(engine)[0]
            == 2 * (UNIQUE["msg-1"] + UNIQUE["msg-2"]) + UNIQUE["msg-3"]
        )

        result = ingest_snapshot(engine, ClaudeAdapter().collect([("laptop", home)]))
        assert (result.written, result.skipped) == (0, 2)
        _assert_counted_once(engine, SCENARIOS["resume"][1])

        # A stored key is never changed by a later identical copy.
        with engine.begin() as connection:
            connection.execute(
                update(ModelCall)
                .where(ModelCall.id == "claude:resumed:model:3")
                .values(dedup_key="f" * 64)
            )
        ingest_snapshot(engine, ClaudeAdapter().collect([("laptop", home)]))
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    text(
                        "SELECT dedup_key FROM model_calls "
                        "WHERE id = 'claude:resumed:model:3'"
                    )
                )
                == "f" * 64
            )


@pytest.mark.parametrize("rotate", [False, True], ids=["dropped", "same-count"])
def test_a_same_rank_copy_with_shifted_calls_never_fills_keys(
    tmp_path: Path, database, rotate: bool
) -> None:
    # A Claude Code subagent collected before its parent keeps a sidechain replay
    # that a later collection filters: same transcript rank, shifted calls.
    home = _home(tmp_path, ("original", "resumed"))
    keyed = ClaudeAdapter().collect([("laptop", home)]).to_dict()
    legacy = json.loads(json.dumps(keyed))
    legacy["schema_version"] = 2
    for call in legacy["model_calls"]:
        call.pop("dedup_key")
    resumed = sorted(
        (call for call in keyed["model_calls"] if ":resumed:" in call["id"]),
        key=lambda call: call["sequence"],
    )
    shifted = [
        {**later, "id": earlier["id"], "sequence": earlier["sequence"]}
        for earlier, later in itertools.pairwise(
            resumed + resumed[:1] if rotate else resumed
        )
    ]
    keyed["model_calls"] = [
        call for call in keyed["model_calls"] if ":resumed:" not in call["id"]
    ] + shifted
    with database() as engine:
        ingest_snapshot(engine, Snapshot.from_dict(legacy))
        result = ingest_snapshot(engine, Snapshot.from_dict(keyed))
        assert result.written == 0
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    text(
                        "SELECT count(*) FROM model_calls WHERE dedup_key IS NOT NULL "
                        "AND conversation_id LIKE '%resumed%'"
                    )
                )
                == 0
            )


def test_copied_subagent_transcripts_follow_child_ownership(
    tmp_path: Path, database
) -> None:
    home = _home(tmp_path, ("original", "forked"))
    agent = [
        {
            "type": "user",
            "sessionId": "original",
            "agentId": "worker",
            "isSidechain": True,
            "uuid": "agent-prompt",
            "timestamp": "2026-11-01T09:01:01Z",
            "message": {"role": "user", "content": CANARY},
        },
        {
            "type": "assistant",
            "sessionId": "original",
            "agentId": "worker",
            "isSidechain": True,
            "uuid": "agent-response",
            "parentUuid": "agent-prompt",
            "requestId": "req-agent",
            "timestamp": "2026-11-01T09:01:02Z",
            "message": {
                "id": "msg-agent",
                "model": MODEL,
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 70, "output_tokens": 7},
                "content": [{"type": "text", "text": CANARY}],
            },
        },
    ]
    for session in ("original", "forked"):
        path = home / "projects" / "p" / session / "subagents" / "agent-worker.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(
                json.dumps({**event, "sessionId": session}) + "\n" for event in agent
            ),
            encoding="utf-8",
        )
    snapshot = ClaudeAdapter().collect([("laptop", home)])
    assert {edge["child_thread_id"] for edge in snapshot.subagents} == {
        "original:agent:worker",
        "forked:agent:worker",
    }
    with database() as engine:
        ingest_snapshot(engine, snapshot)
        payload = _dashboard_payload(engine)
        # Both relationships are kept with their child conversations (ADR 0011);
        # only the owner of the copied child response keeps its tokens.
        assert sorted(row["tokens"] for row in payload["subagents"]) == [0, 77]
        assert _report_total(engine) == (
            _expected(SCENARIOS["fork"][1]) + 77,
            len(SCENARIOS["fork"][1]) + 1,
        )
        stored = sorted(row["tokens_used"] for row in read_table(engine, "subagents"))
        assert stored == [77, 77]
