"""OpenHands Agent Canvas forks count each model response once (ADR 0010).

The fixtures reproduce the layout agent server 1.66.0 wrote for synthetic
conversations: ``base_state.json``, ``events/event-*.json``, and ``meta.json``.
A fork copies events with their IDs, timestamps, and response IDs, and with
``reset_metrics=false`` deep-copies every source token usage, even for a branch
fork. ``meta.json`` names the source but not the reset choice.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from storage_helpers import read_table

from cli_consumption.adapters import openhands as openhands_module
from cli_consumption.adapters.openhands import (
    AGENT_SERVER_SOURCE,
    OpenHandsAdapter,
    OpenHandsConversationDirectoryAdapter,
)
from cli_consumption.adapters.registry import (
    ADAPTER_SPECS,
    detect_local_sources,
    has_provider_data,
)
from cli_consumption.dashboard import generate_dashboard
from cli_consumption.exporting import export_csv
from cli_consumption.models import Snapshot
from cli_consumption.storage import TABLES, create_database_engine, ingest_snapshot
from cli_consumption.usage_report import UsageQuery, aggregate_usage

CANARY = "privacy canary canvas"
MODEL = "openai/stub-model"
SOURCE = "da6a305b-9850-45cb-bcc7-35d623cc3c30"
FORK_KEEP = "197752b0-536f-4b07-aeb7-e29052cb80ef"
FORK_RESET = "62b8c836-7c7e-4ba3-8590-bc3ff24440d3"
FORK_BRANCH = "c4e5c60d-18c5-42a7-8a33-a6ddb82c69da"
CHILD = "c53b7ca2-6953-46e0-89ac-1179abf8792f"


def usage(number: int, response_id: str | None = None) -> dict[str, Any]:
    """Synthetic per-call usage: response ``rN`` totals ``110 * N`` tokens."""
    return {
        "model": MODEL,
        "prompt_tokens": 100 * number,
        "completion_tokens": 10 * number,
        "cache_read_tokens": 5 * number,
        "cache_write_tokens": 0,
        "reasoning_tokens": number,
        "context_window": 0,
        "per_turn_token": 110 * number,
        "response_id": f"r{number}" if response_id is None else response_id,
    }


def prompt(event_id: str, second: int) -> dict[str, Any]:
    return {
        "kind": "MessageEvent",
        "id": event_id,
        "timestamp": f"2026-11-20T10:00:{second:02d}.000001",
        "source": "user",
        "llm_message": {"role": "user", "content": [{"text": CANARY}]},
        "extended_content": [{"text": CANARY}],
    }


def action(event_id: str, second: int, response_id: str) -> dict[str, Any]:
    return {
        "kind": "ActionEvent",
        "id": event_id,
        "timestamp": f"2026-11-20T10:00:{second:02d}.000001",
        "source": "agent",
        "llm_response_id": response_id,
        "tool_name": "finish",
        "tool_call": {"arguments": CANARY},
        "action": {"message": CANARY},
        "thought": [{"text": CANARY}],
    }


SOURCE_EVENTS = [
    {
        "kind": "SystemPromptEvent",
        "id": "e-system",
        "timestamp": "2026-11-20T10:00:00.000001",
        "source": "agent",
        "system_prompt": {"text": CANARY},
    },
    prompt("e-prompt-1", 1),
    action("e-action-1", 2, "r2"),
    {
        "kind": "ConversationStateUpdateEvent",
        "id": "e-state",
        "timestamp": "2026-11-20T10:00:03.000001",
        "source": "environment",
        "key": "stats",
        "value": {"usage_to_metrics": {"agent": {"token_usages": [usage(99)]}}},
    },
    prompt("e-prompt-2", 4),
    action("e-action-2", 5, "r3"),
]


def write_conversation(
    conversations: Path,
    conversation_id: str,
    events: list[dict[str, Any]],
    token_usages: list[dict[str, Any]],
    *,
    meta: dict[str, Any] | str | None = None,
    agent_kind: Any = "Agent",
    extra_metrics: dict[str, Any] | None = None,
) -> Path:
    directory = conversations / conversation_id.replace("-", "")
    (directory / "events").mkdir(parents=True)
    metrics: dict[str, Any] = {
        "agent": {
            "model_name": MODEL,
            "accumulated_cost": 9.99,
            "token_usages": token_usages,
            "costs": [{"cost": 9.99, "prompt": CANARY}],
        }
    }
    metrics.update(extra_metrics or {})
    root = {
        "id": conversation_id,
        "execution_status": "finished",
        "agent": {
            "kind": agent_kind,
            "llm": {"model": MODEL, "api_key": CANARY, "base_url": CANARY},
            "acp_command": [CANARY],
        },
        "workspace": {"working_dir": f"/srv/{CANARY}"},
        "secret_registry": {"secret_sources": {"token": CANARY}},
        "stats": {"usage_to_metrics": metrics},
    }
    (directory / "base_state.json").write_text(json.dumps(root), encoding="utf-8")
    for index, event in enumerate(events):
        (directory / "events" / f"event-{index:05d}-{event['id']}.json").write_text(
            json.dumps(event), encoding="utf-8"
        )
    if meta is not None:
        (directory / "meta.json").write_text(
            meta if isinstance(meta, str) else json.dumps(meta), encoding="utf-8"
        )
    return directory


def meta(
    conversation_id: str,
    *,
    forked_from: str | None = None,
    branch_at: str | None = None,
    parent: str | None = None,
) -> dict[str, Any]:
    return {
        "id": conversation_id,
        "title": CANARY,
        "initial_message": {"content": [{"text": CANARY}]},
        "secrets": {"token": CANARY},
        "tags": {"note": CANARY},
        "metrics": None,
        "created_at": "2026-11-20T09:00:30.000001Z",
        "updated_at": "2026-11-20T09:00:40.000001Z",
        "forked_from_conversation_id": forked_from,
        "forked_from_event_id": branch_at,
        "parent_conversation_id": parent,
    }


def canvas_store(conversations: Path) -> dict[str, Path]:
    """Source, three forks, and a child, as agent server 1.66.0 persisted them."""
    source_hex = SOURCE.replace("-", "")
    fork_turn = [prompt("e-fork-prompt", 30)]
    return {
        "source": write_conversation(
            conversations,
            SOURCE,
            SOURCE_EVENTS,
            [usage(1), usage(2), usage(3)],
            meta=meta(SOURCE),
        ),
        # reset_metrics=false: all source usage copied, then r4 (no event), r5.
        "fork_keep": write_conversation(
            conversations,
            FORK_KEEP,
            [*SOURCE_EVENTS, *fork_turn, action("e-keep-action", 31, "r5")],
            [usage(1), usage(2), usage(3), usage(4), usage(5)],
            meta=meta(FORK_KEEP, forked_from=source_hex),
        ),
        # reset_metrics=true: copied events keep r2 and r3 without their usage.
        "fork_reset": write_conversation(
            conversations,
            FORK_RESET,
            [*SOURCE_EVENTS, *fork_turn, action("e-reset-action", 32, "r7")],
            [usage(6), usage(7)],
            meta=meta(FORK_RESET, forked_from=source_hex),
        ),
        # Branch at the first action: r3 is copied although its event is not.
        "fork_branch": write_conversation(
            conversations,
            FORK_BRANCH,
            [*SOURCE_EVENTS[:3], *fork_turn, action("e-branch-action", 33, "r8")],
            [usage(1), usage(2), usage(3), usage(8)],
            meta=meta(FORK_BRANCH, forked_from=source_hex, branch_at="e-action-1"),
        ),
        # A child starts with fresh events and metrics.
        "child": write_conversation(
            conversations,
            CHILD,
            [prompt("e-child-prompt", 40), action("e-child-action", 41, "r9")],
            [usage(9)],
            meta=meta(CHILD, parent=SOURCE),
        ),
    }


def unique_total(*numbers: int) -> int:
    return sum(110 * number for number in numbers)


ALL_RESPONSES = tuple(range(1, 10))


def report(engine: Any) -> tuple[int, int]:
    totals = aggregate_usage(engine, UsageQuery()).totals
    assert totals.tokens is not None
    return totals.tokens.total, totals.calls


def by_conversation(snapshot: Snapshot, conversation_id: str) -> list[dict[str, Any]]:
    return [
        call
        for call in snapshot.model_calls
        if call["conversation_id"] == f"openhands:{conversation_id}"
    ]


@pytest.fixture
def engine(tmp_path: Path) -> Any:
    engine = create_database_engine(tmp_path / "usage.sqlite")
    yield engine
    engine.dispose()


def test_reads_the_canvas_layout_and_keys_each_response(tmp_path: Path) -> None:
    home = tmp_path / "agent-canvas"
    canvas_store(home / "conversations")

    snapshot = OpenHandsAdapter().collect([("laptop", home)])

    assert snapshot.malformed_records == 0
    assert {value["source"] for value in snapshot.conversations} == {
        AGENT_SERVER_SOURCE
    }
    keep = by_conversation(snapshot, FORK_KEEP)
    # New calls follow the copied ones in event order; calls without an event last.
    assert [call["id"] for call in keep] == [
        f"openhands:{FORK_KEEP}:model:{sequence}" for sequence in range(1, 6)
    ]
    assert [call["total_tokens"] for call in keep] == [220, 330, 550, 110, 440]
    assert keep[2]["turn_id"] == f"openhands:{FORK_KEEP}:e-fork-prompt"
    assert [call["turn_id"] for call in keep[3:]] == [None, None]
    source_keys = {call["dedup_key"] for call in by_conversation(snapshot, SOURCE)}
    assert len(source_keys) == 3
    assert None not in source_keys
    assert source_keys < {call["dedup_key"] for call in keep}
    assert all(len(call["dedup_key"]) == 64 for call in snapshot.model_calls)
    assert "r1" not in json.dumps([call["dedup_key"] for call in keep])


def test_reset_fork_emits_no_call_for_copied_responses(tmp_path: Path) -> None:
    home = tmp_path / "agent-canvas"
    canvas_store(home / "conversations")

    snapshot = OpenHandsAdapter().collect([("laptop", home)])

    reset = by_conversation(snapshot, FORK_RESET)
    assert [call["total_tokens"] for call in reset] == [770, 660]
    assert reset[0]["turn_id"] == f"openhands:{FORK_RESET}:e-fork-prompt"
    conversation = next(
        value
        for value in snapshot.conversations
        if value["id"] == f"openhands:{FORK_RESET}"
    )
    assert conversation["model_calls"] == 2
    assert conversation["total_tokens"] == unique_total(6, 7)


def test_branch_fork_keeps_usage_copied_beyond_its_branch(tmp_path: Path) -> None:
    home = tmp_path / "agent-canvas"
    canvas_store(home / "conversations")

    snapshot = OpenHandsAdapter().collect([("laptop", home)])

    branch = {
        call["total_tokens"]: call for call in by_conversation(snapshot, FORK_BRANCH)
    }
    assert set(branch) == {110, 220, 330, 880}
    assert branch[220]["turn_id"] == f"openhands:{FORK_BRANCH}:e-prompt-1"
    assert branch[880]["turn_id"] == f"openhands:{FORK_BRANCH}:e-fork-prompt"
    assert branch[330]["turn_id"] is None
    assert branch[330]["timestamp"] is None


def test_reports_count_each_response_once_across_stores_and_batches(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversations = tmp_path / "agent-canvas" / "conversations"
    store = canvas_store(conversations)
    # Each conversation in its own store, collected one batch at a time.
    homes = []
    for name, directory in store.items():
        home = tmp_path / name
        (home / "conversations").mkdir(parents=True)
        shutil.copytree(directory, home / "conversations" / directory.name)
        homes.append(("laptop", home))
    monkeypatch.setattr(openhands_module, "INCREMENTAL_CANDIDATES_PER_BATCH", 1)

    batches = list(OpenHandsAdapter().collect_incrementally(homes))

    assert len(batches) == 5
    for batch in batches:
        ingest_snapshot(engine, batch.snapshot)
    assert report(engine) == (unique_total(*ALL_RESPONSES), len(ALL_RESPONSES))
    assert len(read_table(engine, "model_calls")) == 15


def test_deleted_source_does_not_double_count_its_forks(
    tmp_path: Path, engine: Any
) -> None:
    home = tmp_path / "agent-canvas"
    store = canvas_store(home / "conversations")
    ingest_snapshot(engine, OpenHandsAdapter().collect([("laptop", home)]))
    before = report(engine)

    shutil.rmtree(store["source"])
    ingest_snapshot(engine, OpenHandsAdapter().collect([("laptop", home)]))

    assert before == (unique_total(*ALL_RESPONSES), len(ALL_RESPONSES))
    assert report(engine) == before


def test_fork_without_its_source_counts_copied_usage_once(
    tmp_path: Path, engine: Any
) -> None:
    home = tmp_path / "agent-canvas"
    store = canvas_store(home / "conversations")
    for name in ("source", "fork_reset", "fork_branch", "child"):
        shutil.rmtree(store[name])

    ingest_snapshot(engine, OpenHandsAdapter().collect([("laptop", home)]))

    assert report(engine) == (unique_total(1, 2, 3, 4, 5), 5)


def test_reingestion_is_idempotent(tmp_path: Path, engine: Any) -> None:
    home = tmp_path / "agent-canvas"
    canvas_store(home / "conversations")
    first = OpenHandsAdapter().collect([("laptop", home)])
    ingest_snapshot(engine, first)
    # Each ingestion appends its own run record; every usage table is unchanged.
    tables = [name for name in TABLES if name != "ingestion_runs"]
    rows = {name: read_table(engine, name) for name in tables}

    second = OpenHandsAdapter().collect([("laptop", home)])
    ingest_snapshot(engine, second)

    assert second.to_dict() == first.to_dict()
    assert {name: read_table(engine, name) for name in tables} == rows
    assert len(read_table(engine, "ingestion_runs")) == 2
    assert report(engine) == (unique_total(*ALL_RESPONSES), len(ALL_RESPONSES))


def test_fork_excludes_usage_it_cannot_separate_from_copied_history(
    tmp_path: Path,
) -> None:
    conversations = tmp_path / "agent-canvas" / "conversations"
    unkeyed = [usage(1), usage(2, response_id=""), usage(3, response_id=None)]
    del unkeyed[2]["response_id"]
    aggregate = {
        "condenser": {
            "model_name": MODEL,
            "token_usages": [],
            "accumulated_token_usage": usage(4, response_id=""),
        }
    }
    write_conversation(
        conversations,
        SOURCE,
        SOURCE_EVENTS[:3],
        unkeyed,
        meta=meta(SOURCE),
        extra_metrics=aggregate,
    )
    write_conversation(
        conversations,
        FORK_KEEP,
        SOURCE_EVENTS[:3],
        unkeyed,
        meta=meta(FORK_KEEP, forked_from=SOURCE),
        extra_metrics=aggregate,
    )

    snapshot = OpenHandsAdapter().collect([("laptop", tmp_path / "agent-canvas")])

    native = by_conversation(snapshot, SOURCE)
    # The native event for r2 keeps a zero-token call; its usage has no ID.
    assert sorted(call["total_tokens"] for call in native) == [0, 110, 220, 330, 440]
    assert [call["dedup_key"] is None for call in native].count(True) == 4
    assert [call["total_tokens"] for call in by_conversation(snapshot, FORK_KEEP)] == [
        110
    ]


@pytest.mark.parametrize(
    "sidecar",
    [
        "not-json",
        "[]",
        json.dumps({"forked_from_conversation_id": 42}),
        json.dumps({"forked_from_conversation_id": CANARY * 100}),
    ],
)
def test_malformed_metadata_is_counted_and_treated_as_a_fork(
    tmp_path: Path, sidecar: str
) -> None:
    conversations = tmp_path / "agent-canvas" / "conversations"
    write_conversation(
        conversations,
        FORK_KEEP,
        [*SOURCE_EVENTS, action("e-unknown", 9, "r-missing")],
        [usage(1), usage(2, response_id="")],
        meta=sidecar,
    )

    snapshot = OpenHandsAdapter().collect([("laptop", tmp_path / "agent-canvas")])

    assert snapshot.malformed_records == 1
    assert snapshot.conversations[0]["source"] == AGENT_SERVER_SOURCE
    assert [call["total_tokens"] for call in snapshot.model_calls] == [110]
    assert CANARY not in str(snapshot.to_dict())


def test_acp_usage_is_never_keyed_and_acp_forks_add_no_usage(tmp_path: Path) -> None:
    conversations = tmp_path / "agent-canvas" / "conversations"
    session = "acp-session-1"
    # ACP records every prompt under its session ID; identical counters included.
    acp_usages = [usage(1, session), usage(1, session), usage(2, session)]
    acp_events = [
        prompt("e-acp-prompt-1", 1),
        action("e-acp-action-1", 2, "3f0c8a4e-random-1"),
        prompt("e-acp-prompt-2", 3),
        action("e-acp-action-2", 4, "3f0c8a4e-random-2"),
    ]
    write_conversation(
        conversations,
        SOURCE,
        acp_events,
        acp_usages,
        meta=meta(SOURCE),
        agent_kind="ACPAgent",
    )
    write_conversation(
        conversations,
        FORK_KEEP,
        acp_events,
        [*acp_usages, usage(3, "acp-session-2")],
        meta=meta(FORK_KEEP, forked_from=SOURCE),
        agent_kind="ACPAgent",
    )

    snapshot = OpenHandsAdapter().collect([("laptop", tmp_path / "agent-canvas")])

    native = by_conversation(snapshot, SOURCE)
    assert [call["total_tokens"] for call in native] == [110, 110, 220]
    assert all(call["dedup_key"] is None for call in native)
    assert all(call["turn_id"] is None for call in native)
    assert by_conversation(snapshot, FORK_KEEP) == []
    turns = [turn for turn in snapshot.turns if SOURCE in turn["id"]]
    assert [turn["status"] for turn in turns] == ["completed", "completed"]


def test_unhashable_agent_kind_is_not_acp(tmp_path: Path) -> None:
    conversations = tmp_path / "agent-canvas" / "conversations"
    write_conversation(
        conversations, SOURCE, SOURCE_EVENTS, [usage(1)], agent_kind=["ACPAgent"]
    )

    snapshot = OpenHandsAdapter().collect([("laptop", tmp_path / "agent-canvas")])

    keyed = [call for call in snapshot.model_calls if call["total_tokens"]]
    assert [call["dedup_key"] is not None for call in keyed] == [True]


def test_conversation_awaiting_its_metadata_is_collected_once_complete(
    tmp_path: Path, engine: Any
) -> None:
    home = tmp_path / "agent-canvas"
    store = canvas_store(home / "conversations")
    # Agent server 1.66.0 writes a fork's state and events before its meta.json.
    sidecar = store["fork_reset"] / "meta.json"
    saved = sidecar.read_bytes()
    sidecar.unlink()

    early = OpenHandsAdapter().collect([("laptop", home)])
    ingest_snapshot(engine, early)
    sidecar.write_bytes(saved)
    ingest_snapshot(engine, OpenHandsAdapter().collect([("laptop", home)]))

    assert f"openhands:{FORK_RESET}" not in {
        value["id"] for value in early.conversations
    }
    assert early.malformed_records == 0
    assert report(engine) == (unique_total(*ALL_RESPONSES), len(ALL_RESPONSES))


def test_explicit_sources_accept_both_layouts(tmp_path: Path) -> None:
    spec = next(spec for spec in ADAPTER_SPECS if spec.name == "openhands")
    home = tmp_path / "agent-canvas"
    canvas_store(home / "conversations")

    assert has_provider_data(spec, home, for_collection=True)
    assert has_provider_data(spec, home / "conversations", for_collection=True)
    assert not has_provider_data(spec, tmp_path / "empty", for_collection=True)


def test_reused_response_ids_with_other_counters_stay_separate(
    tmp_path: Path, engine: Any
) -> None:
    conversations = tmp_path / "agent-canvas" / "conversations"
    write_conversation(
        conversations, SOURCE, SOURCE_EVENTS[:2], [usage(1, "chatcmpl-123")]
    )
    write_conversation(
        conversations, CHILD, SOURCE_EVENTS[:2], [usage(2, "chatcmpl-123")]
    )

    ingest_snapshot(
        engine, OpenHandsAdapter().collect([("laptop", tmp_path / "agent-canvas")])
    )

    assert report(engine) == (unique_total(1, 2), 2)


def test_detects_canvas_stores_next_to_cli_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = next(spec for spec in ADAPTER_SPECS if spec.name == "openhands")
    home = tmp_path / "home"
    canvas_store(home / ".openhands" / "agent-canvas" / "conversations")
    cli = tmp_path / "cli-conversations"
    write_conversation(cli, CHILD.replace("c53b", "aaaa"), SOURCE_EVENTS, [usage(1)])
    monkeypatch.setenv("HOME", str(home))
    for variable in (
        "OPENHANDS_CONVERSATIONS_DIR",
        "OPENHANDS_PERSISTENCE_DIR",
        "OH_CONVERSATIONS_PATH",
    ):
        monkeypatch.delenv(variable, raising=False)

    canvas = home / ".openhands" / "agent-canvas" / "conversations"
    default = detect_local_sources(spec, for_collection=True)
    assert default.paths == (canvas,)
    assert default.adapter_type is None
    snapshot = OpenHandsAdapter().collect([("laptop", path) for path in default.paths])
    assert len(snapshot.conversations) == 5

    monkeypatch.setenv("OPENHANDS_CONVERSATIONS_DIR", str(cli))
    mixed = detect_local_sources(spec, for_collection=True)
    assert mixed.paths == (cli, canvas)
    assert mixed.adapter_type is OpenHandsConversationDirectoryAdapter
    snapshot = OpenHandsConversationDirectoryAdapter().collect(
        [("laptop", path) for path in mixed.paths]
    )
    assert len(snapshot.conversations) == 6

    monkeypatch.delenv("OPENHANDS_CONVERSATIONS_DIR")
    moved = tmp_path / "moved"
    shutil.move(canvas, moved)
    monkeypatch.setenv("OH_CONVERSATIONS_PATH", str(moved))
    override = detect_local_sources(spec, for_collection=True)
    assert override.paths == (moved,)
    assert override.adapter_type is None
    snapshot = OpenHandsAdapter().collect([("laptop", path) for path in override.paths])
    assert len(snapshot.conversations) == 5


def test_direct_fallback_does_not_hide_a_missing_store(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    (empty / "not-a-conversation").mkdir(parents=True)
    with pytest.raises(ValueError, match="Missing OpenHands conversations directory"):
        OpenHandsAdapter().collect([("laptop", empty)])


def test_privacy_canary_is_absent_from_storage_and_exports(
    tmp_path: Path, engine: Any
) -> None:
    home = tmp_path / "agent-canvas"
    canvas_store(home / "conversations")
    snapshot = OpenHandsAdapter().collect([("laptop", home)])
    assert CANARY not in str(snapshot.to_dict())

    ingest_snapshot(engine, snapshot)
    rows = {name: read_table(engine, name) for name in TABLES}
    assert CANARY not in json.dumps(rows, default=str)
    output = tmp_path / "reports"
    paths = export_csv(engine, output)
    dashboard = output / "dashboard.html"
    generate_dashboard(engine, dashboard)
    assert all(CANARY not in path.read_text() for path in paths)
    assert CANARY not in dashboard.read_text()
    assert all("dedup_key" not in path.read_text() for path in paths)
