"""Codex forks, compactions, and re-emitted token counts count once (ADR 0010).

Codex reports each response's usage in a ``token_count`` event whose
``total_token_usage`` accumulates every earlier response of the thread lineage.
A legacy ``/fork`` copies the parent's rollout items, token counts included, into
the child rollout with new line timestamps and the original turn identifiers.
Rate-limit updates and compactions re-emit a token count without advancing the
cumulative usage. Every copy is stored, and reporting counts one call per key.
"""

from __future__ import annotations

import csv
import json
import os
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.schema import CreateSchema, DropSchema
from storage_helpers import read_table
from typer.testing import CliRunner

from cli_consumption.adapters import codex as codex_module
from cli_consumption.adapters._codex_zstd import zstd
from cli_consumption.adapters.codex import CodexAdapter
from cli_consumption.cli import app
from cli_consumption.dashboard import _dashboard_payload, generate_dashboard
from cli_consumption.exporting import export_csv
from cli_consumption.models import Snapshot
from cli_consumption.reporting import iter_report_rows
from cli_consumption.storage import create_database_engine, ingest_snapshot
from cli_consumption.usage_report import UsageQuery, aggregate_usage

CANARY = "privacy canary forked rollout"
MODEL = "gpt-5.5-codex"
FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
# Real total tokens of each unique response.
UNIQUE = {
    "r1": 101,
    "r2": 201,
    "r3": 401,
    "r4": 801,
    "r5": 1601,
    "r6": 3201,
}
ESTIMATE = 50_000


def _usage(total: int) -> dict[str, int]:
    return {
        "input_tokens": total - 1,
        "cached_input_tokens": 0,
        "output_tokens": 1,
        "reasoning_output_tokens": 0,
        "total_tokens": total,
    }


def _add(left: dict[str, int], right: dict[str, int]) -> dict[str, int]:
    return {name: left[name] + right[name] for name in FIELDS}


@dataclass
class Rollout:
    """A synthetic rollout written as Codex does, without any real content."""

    thread: str
    forked_from: str | None = None
    session: str | None = None
    clock: int = 0
    events: list[dict[str, Any]] = field(default_factory=list)
    total: dict[str, int] = field(default_factory=lambda: dict.fromkeys(FIELDS, 0))

    def __post_init__(self) -> None:
        payload: dict[str, Any] = {
            "id": self.thread,
            "session_id": self.session or self.thread,
            "cwd": "/srv/work/acme/service",
            "originator": "codex_cli_rs",
            "cli_version": "0.173.0",
            "base_instructions": {"text": CANARY},
        }
        if self.forked_from is not None:
            payload["forked_from_id"] = self.forked_from
        self.events.append(self._line("session_meta", payload))

    def _line(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.clock += 1
        minute, second = divmod(self.clock, 60)
        return {
            "timestamp": f"2026-11-01T{9 + minute // 60:02d}:{minute % 60:02d}:"
            f"{second:02d}.000Z",
            "type": kind,
            "payload": payload,
        }

    def token_count(self, last: dict[str, int] | None) -> None:
        info = {
            "total_token_usage": dict(self.total),
            "last_token_usage": last,
            "model_context_window": 258_400,
        }
        self.events.append(
            self._line(
                "event_msg",
                {"type": "token_count", "info": info, "rate_limits": {"plan": CANARY}},
            )
        )

    def response(self, name: str) -> None:
        usage = _usage(UNIQUE[name])
        self.total = _add(self.total, usage)
        self.events.append(
            self._line(
                "response_item",
                {"type": "message", "role": "assistant", "content": CANARY},
            )
        )
        self.token_count(usage)

    def rate_limit_update(self) -> None:
        """Re-emit the current usage, as ``update_rate_limits`` does."""
        self.token_count(self.events_last_usage())

    def compaction(self) -> None:
        """Compact, then re-emit the usage with an estimate as the last usage."""
        self.events.append(
            self._line("compacted", {"message": CANARY, "replacement_history": []})
        )
        self.token_count({**dict.fromkeys(FIELDS, 0), "total_tokens": ESTIMATE})

    def events_last_usage(self) -> dict[str, int] | None:
        for event in reversed(self.events):
            if event["payload"].get("type") == "token_count":
                return event["payload"]["info"]["last_token_usage"]
        return None

    def turn(self, turn_id: str, *responses: str, **extra: bool) -> Rollout:
        self.events.append(
            self._line("turn_context", {"turn_id": turn_id, "model": MODEL})
        )
        self.events.append(
            self._line("event_msg", {"type": "task_started", "turn_id": turn_id})
        )
        if extra.get("rate_limit_first"):
            self.rate_limit_update()
        for name in responses:
            self.response(name)
        if extra.get("compact"):
            self.compaction()
        self.events.append(
            self._line("event_msg", {"type": "task_complete", "turn_id": turn_id})
        )
        return self

    def fork(self, thread: str, *, at: int | None = None) -> Rollout:
        """Copy history into a new thread as a legacy Codex fork does.

        Copied items keep their payloads, turn identifiers included, but are
        written again with the fork time; the cumulative usage is seeded from the
        last copied token count.
        """
        child = Rollout(
            thread, forked_from=self.thread, session=thread, clock=self.clock + 100
        )
        copied = self.events if at is None else self.events[:at]
        for event in copied:
            child.events.append(child._line(event["type"], event["payload"]))
        for event in reversed(copied):
            if event["payload"].get("type") == "token_count":
                child.total = dict(event["payload"]["info"]["total_token_usage"])
                break
        child.events.append(
            child._line(
                "event_msg",
                {"type": "thread_settings_applied", "thread_settings": {}},
            )
        )
        return child


def _lineage() -> dict[str, Rollout]:
    """A parent, a fork, a fork of the fork, and two sibling forks."""
    parent = Rollout("parent").turn("turn-1", "r1").turn("turn-2", "r2", compact=True)
    child = parent.fork("child").turn("turn-3", "r3", rate_limit_first=True)
    grandchild = child.fork("grandchild").turn("turn-4", "r4")
    return {
        "parent": parent,
        "child": child,
        "grandchild": grandchild,
        # Siblings forked at the same point with identical usage, distinct turns.
        "sibling-a": parent.fork("sibling-a").turn("turn-5", "r5"),
        "sibling-b": parent.fork("sibling-b").turn("turn-6", "r5"),
    }


SCENARIOS = {
    "single": (("parent",), ("r1", "r2")),
    "fork": (("parent", "child"), ("r1", "r2", "r3")),
    "fork-of-fork": (("parent", "child", "grandchild"), ("r1", "r2", "r3", "r4")),
    "fork-without-parent": (("child",), ("r1", "r2", "r3")),
    "siblings": (("parent", "sibling-a", "sibling-b"), ("r1", "r2", "r5", "r5")),
    "all": (
        ("parent", "child", "grandchild", "sibling-a", "sibling-b"),
        ("r1", "r2", "r3", "r4", "r5", "r5"),
    ),
}


def _write(
    home: Path, rollout: Rollout, *, compressed: bool = False, archived: bool = False
) -> Path:
    directory = home / ("archived_sessions" if archived else "sessions/2026/11/01")
    directory.mkdir(parents=True, exist_ok=True)
    (home / "sessions").mkdir(exist_ok=True)
    data = "".join(json.dumps(event) + "\n" for event in rollout.events).encode()
    path = directory / f"rollout-2026-11-01T09-00-00-{rollout.thread}.jsonl"
    if compressed:
        path = path.with_name(f"{path.name}.zst")
        data = zstd.compress(data)
    path.write_bytes(data)
    return path


def _home(
    tmp_path: Path,
    threads: tuple[str, ...],
    name: str = "codex",
    *,
    compressed: tuple[str, ...] = (),
) -> Path:
    home = tmp_path / name
    (home / "sessions").mkdir(parents=True, exist_ok=True)
    rollouts = _lineage()
    for thread in threads:
        _write(home, rollouts[thread], compressed=thread in compressed)
    return home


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


def _expected(responses: tuple[str, ...]) -> int:
    return sum(UNIQUE[name] for name in responses)


def _report_total(engine: Engine) -> tuple[int, int]:
    totals = aggregate_usage(engine, UsageQuery()).totals
    assert totals.tokens is not None
    return totals.tokens.total, totals.calls


def _surface_totals(engine: Engine) -> dict[str, int]:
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


def _assert_counted_once(engine: Engine, responses: tuple[str, ...]) -> None:
    expected = _expected(responses)
    assert _surface_totals(engine) == {
        "report": expected,
        "report_calls": len(responses),
        "dashboard_calls": expected,
        "dashboard_call_count": len(responses),
        "conversations": expected,
        "conversation_calls": len(responses),
        "turns": expected,
        "turn_calls": len(responses),
    }


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_forks_compactions_and_re_emissions_are_counted_once(
    tmp_path: Path, database, scenario: str
) -> None:
    threads, responses = SCENARIOS[scenario]
    snapshot = CodexAdapter().collect([("laptop", _home(tmp_path, threads))])
    Snapshot.from_dict(snapshot.to_dict())

    with database() as engine:
        ingest_snapshot(engine, snapshot)
        stored = read_table(engine, "model_calls")
        # Every token count is stored unchanged; only reporting deduplicates.
        assert len(stored) > len(responses)
        assert sum(row["total_tokens"] for row in stored) > _expected(responses)
        assert all(row["dedup_key"] is not None for row in stored)
        _assert_counted_once(engine, responses)


def test_re_emissions_keep_the_key_of_the_response_they_repeat(
    tmp_path: Path,
) -> None:
    snapshot = CodexAdapter().collect([("laptop", _home(tmp_path, ("child",)))])
    calls = sorted(snapshot.model_calls, key=lambda call: call["sequence"])
    # Copied r1, copied r2, copied compaction estimate, rate-limit re-emission
    # at the start of the child's own turn, then the child's own r3.
    assert [call["total_tokens"] for call in calls] == [
        UNIQUE["r1"],
        UNIQUE["r2"],
        ESTIMATE,
        ESTIMATE,
        UNIQUE["r3"],
    ]
    keys = [call["dedup_key"] for call in calls]
    assert keys[1] == keys[2] == keys[3]
    assert len({keys[0], keys[1], keys[4]}) == 3
    # The re-emission crosses a turn boundary but keeps the original turn's key.
    assert calls[3]["turn_id"] == "codex:child:turn-3"
    assert calls[1]["turn_id"] == "codex:child:turn-2"


def test_the_earliest_copy_owns_a_response(tmp_path: Path, database) -> None:
    snapshot = CodexAdapter().collect(
        [("laptop", _home(tmp_path, ("parent", "child")))]
    )
    with database() as engine:
        ingest_snapshot(engine, snapshot)
        with engine.connect() as connection:
            owned = sorted(
                row["id"] for row in iter_report_rows(connection, "model_calls")
            )
            conversations = {
                row["id"]: (row["model_calls"], row["total_tokens"])
                for row in iter_report_rows(connection, "conversations")
            }
            turns = {
                row["id"]: (row["model_calls"], row["total_tokens"])
                for row in iter_report_rows(connection, "turns")
            }
    # The parent wrote its responses before the fork copied them; within one
    # rollout the response precedes its re-emissions.
    assert owned == [
        "codex:child:model:5",
        "codex:parent:model:1",
        "codex:parent:model:2",
    ]
    assert conversations == {
        "codex:parent": (2, UNIQUE["r1"] + UNIQUE["r2"]),
        "codex:child": (1, UNIQUE["r3"]),
    }
    assert turns["codex:parent:turn-2"] == (1, UNIQUE["r2"])
    assert turns["codex:child:turn-2"] == (0, 0)
    assert turns["codex:child:turn-3"] == (1, UNIQUE["r3"])


def test_ownership_is_independent_of_collection_order_and_machines(
    tmp_path: Path, database
) -> None:
    threads = ("parent", "child", "grandchild")
    snapshots = {
        thread: CodexAdapter().collect(
            [(f"machine-{thread}", _home(tmp_path, (thread,), f"home-{thread}"))]
        )
        for thread in threads
    }
    results = []
    for order in (threads, tuple(reversed(threads)), ("child", "grandchild", "parent")):
        with database() as engine:
            for thread in order:
                ingest_snapshot(engine, snapshots[thread])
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
            _assert_counted_once(engine, SCENARIOS["fork-of-fork"][1])
    assert results[0] == results[1] == results[2]


def test_compressed_and_plain_copies_share_keys(tmp_path: Path, database) -> None:
    plain = CodexAdapter().collect([("laptop", _home(tmp_path, ("parent", "child")))])
    mixed = CodexAdapter().collect(
        [
            (
                "desktop",
                _home(tmp_path, ("parent", "child"), "zst", compressed=("parent",)),
            )
        ]
    )
    assert sorted(call["dedup_key"] for call in plain.model_calls) == sorted(
        call["dedup_key"] for call in mixed.model_calls
    )
    # The same rollout compressed on one machine and plain on another.
    first = _home(tmp_path, ("parent",), "first", compressed=("parent",))
    second = _home(tmp_path, ("parent", "child"), "second")
    with database() as engine:
        ingest_snapshot(
            engine, CodexAdapter().collect([("first", first), ("second", second)])
        )
        assert len(read_table(engine, "conversations")) == 2
        _assert_counted_once(engine, SCENARIOS["fork"][1])


def test_batched_collection_and_replays_are_idempotent(
    tmp_path: Path, database
) -> None:
    home = _home(tmp_path, SCENARIOS["all"][0], compressed=("child",))
    with database() as engine:
        with mock.patch.object(codex_module, "INCREMENTAL_CANDIDATES_PER_BATCH", 1):
            batches = list(CodexAdapter().collect_incrementally([("laptop", home)]))
        assert len(batches) > 1
        for batch in batches:
            ingest_snapshot(engine, batch.snapshot)
        stored = read_table(engine, "model_calls")
        _assert_counted_once(engine, SCENARIOS["all"][1])

        result = ingest_snapshot(engine, CodexAdapter().collect([("laptop", home)]))
        assert result.written == 0
        for batch in reversed(batches):
            ingest_snapshot(engine, batch.snapshot)
        assert read_table(engine, "model_calls") == stored
        _assert_counted_once(engine, SCENARIOS["all"][1])


def test_copies_survive_deletion_of_the_parent_rollout(
    tmp_path: Path, database
) -> None:
    home = _home(tmp_path, ("parent", "child"))
    with database() as engine:
        ingest_snapshot(engine, CodexAdapter().collect([("laptop", home)]))
        next((home / "sessions").rglob("*-parent.jsonl")).unlink()
        ingest_snapshot(engine, CodexAdapter().collect([("laptop", home)]))
        _assert_counted_once(engine, SCENARIOS["fork"][1])


def test_an_identical_recollection_fills_keys_left_null_by_an_older_release(
    tmp_path: Path, database
) -> None:
    home = _home(tmp_path, ("parent", "child"))
    legacy = CodexAdapter().collect([("laptop", home)]).to_dict()
    legacy["schema_version"] = 2
    for call in legacy["model_calls"]:
        call.pop("dedup_key")
    with database() as engine:
        ingest_snapshot(engine, Snapshot.from_dict(legacy))
        inflated, calls = _report_total(engine)
        assert inflated == 2 * (UNIQUE["r1"] + UNIQUE["r2"] + ESTIMATE) + (
            ESTIMATE + UNIQUE["r3"]
        )
        assert calls == 8

        result = ingest_snapshot(engine, CodexAdapter().collect([("laptop", home)]))
        assert (result.written, result.skipped) == (0, 2)
        _assert_counted_once(engine, SCENARIOS["fork"][1])


def _with_state(home: Path, edges: list[tuple[str, str, int]]) -> None:
    with closing(sqlite3.connect(home / "state_5.sqlite")) as connection:
        connection.executescript(
            """
            CREATE TABLE thread_spawn_edges (
                parent_thread_id, child_thread_id, status
            );
            CREATE TABLE threads (
                id, created_at_ms, updated_at_ms, agent_role, tokens_used
            );
            """
        )
        for parent, child, tokens_used in edges:
            connection.execute(
                "INSERT INTO thread_spawn_edges VALUES (?, ?, 'completed')",
                (parent, child),
            )
            connection.execute(
                "INSERT INTO threads VALUES (?, 1, 2, 'worker', ?)",
                (child, tokens_used),
            )
        connection.commit()


def test_subagent_counters_lose_inherited_copies_but_never_re_emissions(
    tmp_path: Path, database
) -> None:
    lineage = _lineage()
    home = _home(tmp_path, ("parent", "child"))
    # A spawned agent re-emits its own usage after a compaction; Codex's thread
    # counter is its cumulative total, which never includes a re-emission.
    agent = Rollout("agent", session="parent").turn("turn-7", "r6", compact=True)
    _write(home, agent)
    _with_state(
        home,
        [
            ("parent", "agent", UNIQUE["r6"]),
            # A legacy fork seeds its counter with the copied cumulative usage.
            ("parent", "child", int(lineage["child"].total["total_tokens"])),
        ],
    )
    snapshot = CodexAdapter().collect([("laptop", home)])
    with database() as engine:
        ingest_snapshot(engine, snapshot)
        with engine.connect() as connection:
            tokens = {
                row["child_thread_id"]: row["tokens_used"]
                for row in iter_report_rows(connection, "subagents")
            }
        assert tokens == {"agent": UNIQUE["r6"], "child": UNIQUE["r3"]}
        assert sorted(
            row["tokens"] for row in _dashboard_payload(engine)["subagents"]
        ) == sorted(tokens.values())
        _assert_counted_once(engine, ("r1", "r2", "r3", "r6"))


def test_malformed_adversarial_and_unidentified_token_counts(
    tmp_path: Path, database
) -> None:
    home = tmp_path / "codex"
    parent = Rollout("parent").turn("turn-1", "r1")
    completed = parent.events.pop()
    # No cumulative usage: no key, so the call is always counted.
    parent.events.append(
        parent._line(
            "event_msg",
            {"type": "token_count", "info": {"last_token_usage": _usage(7)}},
        )
    )
    # Invalid cumulative counters are ignored field by field.
    parent.events.append(
        parent._line(
            "event_msg",
            {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": "1",
                        "output_tokens": True,
                        "total_tokens": 3,
                    },
                    "last_token_usage": _usage(9),
                },
            },
        )
    )
    parent.events.append(completed)
    # An unsafe turn identifier falls back to the conversation anchor.
    parent.events.append(
        parent._line("turn_context", {"turn_id": f"{CANARY} turn", "model": MODEL})
    )
    parent.response("r2")
    parent.rate_limit_update()
    _write(home, parent)
    child = parent.fork("child")
    lines = [json.dumps(event) for event in child.events]
    lines[2:2] = ["{not json", "[]", '{"type": "event_msg", "payload": 7}']
    path = _write(home, child)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    snapshot = CodexAdapter().collect([("laptop", home)])
    assert snapshot.malformed_records == 2
    by_conversation: dict[str, list[str | None]] = {}
    for call in sorted(snapshot.model_calls, key=lambda call: call["sequence"]):
        by_conversation.setdefault(call["conversation_id"], []).append(
            call["dedup_key"]
        )
    parent_keys = by_conversation["codex:parent"]
    child_keys = by_conversation["codex:child"]
    assert parent_keys[0] == child_keys[0] is not None
    assert parent_keys[1] is None and child_keys[1] is None
    assert parent_keys[2] == child_keys[2] is not None
    # Conversation-anchored keys deduplicate re-emissions within a rollout only.
    assert parent_keys[3] == parent_keys[4] != child_keys[3] == child_keys[4]
    serialized = json.dumps(snapshot.to_dict())
    assert CANARY not in serialized
    for call in snapshot.model_calls:
        assert call["dedup_key"] is None or int(call["dedup_key"], 16) >= 0
    with database() as engine:
        ingest_snapshot(engine, snapshot)
        tokens, calls = _report_total(engine)
    # Shared keys count once; the unkeyed and conversation-anchored copies twice.
    assert (tokens, calls) == (UNIQUE["r1"] + 9 + 2 * (7 + UNIQUE["r2"]), 6)


def test_keys_never_reach_reports_exports_or_dashboards(tmp_path: Path) -> None:
    home = _home(tmp_path, SCENARIOS["all"][0])
    snapshot = CodexAdapter().collect([("laptop", home)])
    serialized = json.dumps(snapshot.to_dict())
    assert CANARY not in serialized
    assert "forked_from_id" not in serialized
    database_path = tmp_path / "usage.sqlite"
    engine = create_database_engine(database_path)
    try:
        ingest_snapshot(engine, snapshot)
        keys = {row["dedup_key"] for row in read_table(engine, "model_calls")}
        for table in ("conversations", "turns", "model_calls", "compaction_events"):
            assert CANARY not in json.dumps(read_table(engine, table), default=str)
        export_csv(engine, tmp_path / "csv")
        dashboard = tmp_path / "dashboard.html"
        generate_dashboard(engine, dashboard)
        dashboard_total = sum(
            row["total_tokens"] for row in _dashboard_payload(engine)["modelCalls"]
        )
    finally:
        engine.dispose()
    with (tmp_path / "csv" / "model_calls.csv").open(encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert "dedup_key" not in rows[0]
    assert sum(int(row["total_tokens"]) for row in rows) == _expected(
        SCENARIOS["all"][1]
    )
    exported = "".join(
        path.read_text(encoding="utf-8") for path in (tmp_path / "csv").glob("*.csv")
    )
    for surface in (exported, dashboard.read_text(encoding="utf-8")):
        assert CANARY not in surface
        assert not any(key in surface for key in keys)

    result = CliRunner().invoke(
        app, ["report", "--database", str(database_path), "--json"]
    )
    assert result.exit_code == 0, result.output
    assert CANARY not in result.output
    assert not any(key in result.output for key in keys)
    report = json.loads(result.stdout)
    assert report["totals"]["tokens"]["total"] == dashboard_total
    assert dashboard_total == _expected(SCENARIOS["all"][1])
    assert report["totals"]["calls"] == len(SCENARIOS["all"][1])


def test_a_cumulative_usage_needs_a_total_and_defaults_absent_counters() -> None:
    cumulative = codex_module._cumulative_usage
    assert cumulative({"cached_input_tokens": 0}) is None
    assert cumulative({"output_tokens": 3, "total_tokens": True}) is None
    assert cumulative({"total_tokens": -1}) is None
    assert cumulative({"total_tokens": 100.9}) is None
    assert cumulative({"total_tokens": 100.0}) == cumulative({"total_tokens": 100})
    assert cumulative({"output_tokens": 1.5, "total_tokens": 100}) != cumulative(
        {"output_tokens": 1, "total_tokens": 100}
    )
    assert cumulative(_usage(101)) == cumulative(
        {**_usage(101), "cache_write_input_tokens": 0}
    )


def test_a_fork_that_writes_omitted_counters_shares_keys(
    tmp_path: Path, database
) -> None:
    home = tmp_path / "codex"
    lineage = _lineage()
    child = lineage["child"]
    # A newer release serializes the counter its source rollout omitted.
    child.events = json.loads(json.dumps(child.events))
    for event in child.events:
        if event["payload"].get("type") == "token_count":
            event["payload"]["info"]["total_token_usage"][
                "cache_write_input_tokens"
            ] = 0
    _write(home, lineage["parent"])
    _write(home, child, compressed=True)
    with database() as engine:
        ingest_snapshot(engine, CodexAdapter().collect([("laptop", home)]))
        _assert_counted_once(engine, ("r1", "r2", "r3"))


def test_a_re_emission_at_the_same_instant_never_owns_its_response(
    tmp_path: Path, database
) -> None:
    home = tmp_path / "codex"
    # Ten calls, so call identifiers no longer sort as their sequence.
    rollout = Rollout("parent").turn("turn-1", *("r1",) * 9, compact=True)
    counts = [
        event
        for event in rollout.events
        if event["payload"].get("type") == "token_count"
    ]
    counts[-1]["timestamp"] = counts[-2]["timestamp"]
    _write(home, rollout)
    with database() as engine:
        ingest_snapshot(engine, CodexAdapter().collect([("laptop", home)]))
        _assert_counted_once(engine, ("r1",) * 9)


def test_a_rollout_without_an_identifier_never_anchors_a_key(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    rollout = Rollout("parent")
    del rollout.events[0]["payload"]["id"]
    rollout.response("r1")
    rollout.turn("turn-1", "r2")
    _write(home, rollout)
    calls = sorted(
        CodexAdapter().collect([("laptop", home)]).model_calls,
        key=lambda call: call["sequence"],
    )
    assert calls[0]["conversation_id"].startswith("codex:content-")
    assert calls[0]["dedup_key"] is None
    assert calls[1]["dedup_key"] is not None
