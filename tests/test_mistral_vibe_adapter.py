from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from storage_helpers import read_table
from typer.testing import CliRunner

from cli_consumption import cli
from cli_consumption.adapters import _shared, mistral_vibe
from cli_consumption.adapters._shared import (
    MAX_PROVIDER_JSONL_BYTES,
    MAX_PROVIDER_JSONL_LINE_BYTES,
)
from cli_consumption.adapters.mistral_vibe import MistralVibeAdapter
from cli_consumption.adapters.registry import diagnose_provider, resolve_adapter_spec
from cli_consumption.dashboard import generate_dashboard
from cli_consumption.exporting import export_csv
from cli_consumption.storage import (
    TABLES,
    create_database_engine,
    ingest_snapshot,
)

CANARY = "mistral vibe privacy canary secret"


def session(home: Path, *, extra: bool = False) -> Path:
    session_dir = home / "logs" / "session" / "session_20260827_vibe0001"
    session_dir.mkdir(parents=True)
    metadata = {
        "session_id": "vibe-session-1",
        "start_time": "2026-08-27T10:00:00Z",
        "end_time": "2026-08-27T10:05:00Z",
        "git_commit": CANARY,
        "git_branch": CANARY,
        "username": CANARY,
        "environment": {
            "working_directory": f"/srv/work/acme/{CANARY}",
            "secret": CANARY,
        },
        "title": CANARY,
        "stats": {
            "steps": 6 if extra else 5,
            "session_prompt_tokens": 100,
            "session_completion_tokens": 20,
            "session_cached_tokens": 40,
            "input_price_per_million": 99,
        },
        "config": {
            "active_model": "devstral-medium-latest",
            "api_key": CANARY,
            "system_prompt": CANARY,
        },
        "system_prompt": {"role": "system", "content": CANARY},
        "tools_available": [{"function": {"name": CANARY}}],
    }
    (session_dir / "meta.json").write_text(json.dumps(metadata), encoding="utf-8")
    messages = [
        {
            "role": "user",
            "message_id": "user-1",
            "content": CANARY,
            "resources": [{"path": CANARY}],
        },
        {
            "role": "assistant",
            "message_id": "assistant-1",
            "content": CANARY,
            "reasoning_content": CANARY,
            "tool_calls": [
                {
                    "id": "call-1",
                    "function": {
                        "name": "bash",
                        "arguments": json.dumps({"secret": CANARY}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call-1",
            "name": "bash",
            "content": CANARY,
            "tool_result": {"output": CANARY},
        },
        {
            "role": "assistant",
            "injected": True,
            "context_boundary": "compaction",
            "content": CANARY,
        },
        {"role": "user", "message_id": "user-2", "content": CANARY},
        {
            "role": "assistant",
            "content": CANARY,
            "tool_calls": [{"function": {"name": CANARY, "arguments": CANARY}}],
        },
    ]
    if extra:
        messages.append(
            {"role": "assistant", "message_id": "assistant-3", "content": CANARY}
        )
    (session_dir / "messages.jsonl").write_text(
        "".join(json.dumps(message) + "\n" for message in messages),
        encoding="utf-8",
    )
    return session_dir


def unified_session(
    home: Path,
    session_id: str,
    *,
    config: dict[str, str] | None = None,
    stored_metadata: dict[str, Any] | None = None,
    legacy_id: str | None = None,
) -> Path:
    directory = home / "logs" / "session" / "unified" / session_id
    directory.mkdir(parents=True)
    if config is not None:
        (directory / "meta.json").write_text(
            json.dumps(
                {
                    "session_id": session_id,
                    "start_time": "2026-11-20T09:00:00Z",
                    "end_time": "2026-11-20T09:12:00Z",
                    "environment": {"working_directory": "/srv/work/acme"},
                    "config": config,
                    "title": CANARY,
                }
            ),
            encoding="utf-8",
        )
    (directory / "listing-summary.json").write_text(
        json.dumps(
            {
                "summary_version": 1,
                "entry": {
                    "session_id": session_id,
                    "session": {
                        "id": session_id,
                        "createdAt": 1795165200000,
                        "updatedAt": 1795165920000,
                        "title": CANARY,
                        "preview": CANARY,
                        "tokenUsage": {
                            "inputTokens": 100,
                            "cachedInputTokens": 70,
                            "outputTokens": 20,
                            "totalTokens": 125,
                        },
                    },
                    "metadata": {
                        "cwd": "/srv/work/acme",
                        "active_model": "catalog-alias",
                        **(stored_metadata or {}),
                    },
                    "import_provenance": (
                        {"source": {"backend": "legacy", "session_id": legacy_id}}
                        if legacy_id
                        else None
                    ),
                },
            }
        ),
        encoding="utf-8",
    )
    return directory


def test_collects_unified_aggregates_and_subagents(tmp_path: Path) -> None:
    home = tmp_path / "vibe"
    unified_session(
        home, "root", config={"model_name": "devstral-2-2512", "active_model": "alias"}
    )
    unified_session(home, "alias", config={"active_model": "metadata-alias"})
    unified_session(home, "child", stored_metadata={"parent_session_id": "root"})

    spec = resolve_adapter_spec("mistral-vibe")
    assert spec is not None
    assert diagnose_provider(spec, home).status == "compatible"
    snapshot = MistralVibeAdapter().collect(
        [("laptop", home)], [("acme", "/srv/work/acme")]
    )
    assert snapshot.malformed_records == 0
    assert [item["id"] for item in snapshot.conversations] == [
        "mistral-vibe:alias",
        "mistral-vibe:child",
        "mistral-vibe:root",
    ]
    assert [call["model"] for call in snapshot.model_calls] == [
        "metadata-alias",
        "catalog-alias",
        "devstral-2-2512",
    ]
    assert all(call["turn_id"] is None for call in snapshot.model_calls)
    root = snapshot.conversations[-1]
    assert root["project"] == "acme"
    assert root["duration_seconds"] == 720
    assert root["model_calls"] == 1
    assert root["uncached_input_tokens"] == 30
    assert root["cached_input_tokens"] == 70
    assert root["output_tokens"] == 20
    assert root["unattributed_tokens"] == 5
    assert root["total_tokens"] == 125
    assert not snapshot.turns
    assert not snapshot.tool_calls
    assert [
        (edge["parent_thread_id"], edge["child_thread_id"], edge["tokens_used"])
        for edge in snapshot.subagents
    ] == [("root", "child", 125)]
    assert CANARY not in json.dumps(snapshot.to_dict())


@pytest.mark.parametrize("incremental", [False, True])
def test_session_root_override_uses_cwd_and_explicit_source_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, incremental: bool
) -> None:
    fallback = tmp_path / "fallback"
    session(fallback)
    home = tmp_path / "relocated"
    unified_session(home, "relocated")
    root = home / "logs" / "session"
    link = tmp_path / CANARY
    link.symlink_to(root, target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VIBE_HOME", str(fallback))
    monkeypatch.setenv("MISTRAL_VIBE_SESSION_ROOT", link.name)
    runner = CliRunner()
    spec = resolve_adapter_spec("mistral-vibe")
    assert spec is not None
    assert diagnose_provider(spec).status == "compatible"
    args = ["collect", "--provider", "mistral-vibe", "--json"]
    if incremental:
        args.append("--incremental")
    database = tmp_path / "override.sqlite"
    explicit = tmp_path / "explicit.sqlite"
    for path, options, expected in (
        (database, [], "relocated"),
        (explicit, ["--source", f"fixture={fallback}"], "vibe-session-1"),
    ):
        result = runner.invoke(cli.app, [*args, "--database", str(path), *options])
        assert result.exit_code == 0, result.output
        assert CANARY not in result.output
        engine = create_database_engine(path)
        try:
            rows = read_table(engine, "conversations")
            assert [
                (row["external_id"], row["normalization_version"]) for row in rows
            ] == [(expected, 2)]
        finally:
            engine.dispose()


@pytest.mark.parametrize("layout", ["log", CANARY, {"layout": CANARY}])
def test_unsupported_layout_refuses_the_whole_session(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, layout: Any
) -> None:
    directory = unified_session(tmp_path, "unsupported", config={})
    current = {
        "store_format": "mistral.vibe.unified-session-store/v1",
        "store_format_minor": 12,
        "session_id": directory.name,
        "layout": layout,
    }
    payload = json.dumps(current).encode()
    (directory / "CURRENT").write_bytes(payload)
    summary = directory / "listing-summary.json"
    data = json.loads(summary.read_text())
    data["entry"]["key"] = {"current_sha256": hashlib.sha256(payload).hexdigest()}
    summary.write_text(json.dumps(data))
    unified_session(tmp_path, "healthy")

    adapter = MistralVibeAdapter()
    sources = [("fixture", tmp_path)]
    with caplog.at_level(logging.WARNING):
        snapshot = adapter.collect(sources)
        batches = list(adapter.collect_incrementally(sources))
    assert snapshot.malformed_records == 1
    assert batches[0].snapshot.to_dict() == snapshot.to_dict()
    assert [row["external_id"] for row in snapshot.conversations] == ["healthy"]
    assert "mistral_vibe_unsupported_session_layout" in caplog.text
    assert CANARY not in caplog.text
    assert CANARY not in json.dumps(snapshot.to_dict())
    spec = resolve_adapter_spec("mistral-vibe")
    assert spec is not None
    assert diagnose_provider(spec, tmp_path).issues == ("malformed-records",)


def test_counts_resumed_migration_once_alongside_legacy_history(
    tmp_path: Path,
) -> None:
    home = tmp_path / "vibe"
    session(home)
    migrated_home = tmp_path / "migration"
    unified_session(migrated_home, "migration-copy", legacy_id="vibe-session-1")
    unresumed = (
        unified_session(migrated_home, "unresumed", legacy_id="vibe-session-1")
        / "listing-summary.json"
    )
    summary = json.loads(unresumed.read_text())
    summary["entry"]["session"]["tokenUsage"] = None
    unresumed.write_text(json.dumps(summary))
    unified_session(
        migrated_home,
        "external",
        stored_metadata={
            "external_import": {"harness": "codex", "session_id": "external-session"}
        },
    )

    adapter = MistralVibeAdapter()
    sources = [("migrated", migrated_home), ("local", home)]
    snapshot = adapter.collect(sources)
    assert [item["id"] for item in snapshot.conversations] == [
        "mistral-vibe:migration-copy",
        "mistral-vibe:vibe-session-1",
    ]
    assert [item["total_tokens"] for item in snapshot.conversations] == [125, 120]
    assert adapter.collect(sources).to_dict() == snapshot.to_dict()
    migrated = adapter.collect([("migrated", migrated_home)])
    spec = resolve_adapter_spec("mistral-vibe")
    assert spec is not None
    assert diagnose_provider(spec, migrated_home).status == "compatible"
    assert [item["id"] for item in migrated.conversations] == [
        "mistral-vibe:migration-copy"
    ]
    assert migrated.malformed_records == 0
    engine = create_database_engine(tmp_path / "migration.sqlite")
    try:
        ingest_snapshot(engine, adapter.collect([("local", home)]))
        assert ingest_snapshot(engine, migrated).written == 1
        assert ingest_snapshot(engine, snapshot).written == 0
        rows = read_table(engine, "conversations")
        assert sum(row["total_tokens"] for row in rows) == 245
        assert (
            sum(row["total_tokens"] for row in read_table(engine, "model_calls")) == 245
        )
    finally:
        engine.dispose()


def publish_unified_projection(
    directory: Path,
    sequence: int,
    total: int,
    public_session: dict[str, Any],
    runtime_metadata: dict[str, Any] | None = None,
) -> str:
    generation = f"{sequence:016d}"
    path = directory / "generations" / generation
    path.mkdir(parents=True)
    current = {
        "store_format": "mistral.vibe.unified-session-store/v1",
        "session_id": directory.name,
        "generation": generation,
        "snapshot_sequence": sequence,
    }
    projection = {
        "projection_state_version": 1,
        "session_id": directory.name,
        "snapshot_sequence": sequence,
        "snapshot": {
            "session": {
                **public_session,
                "tokenUsage": {
                    "inputTokens": total - 20,
                    "cachedInputTokens": 70,
                    "outputTokens": 20,
                    "totalTokens": total,
                },
            },
            "history": {"entries": [{"content": CANARY}]},
        },
    }
    (path / "projection-state.json").write_text(json.dumps(projection))
    if runtime_metadata is not None:
        (path / "runtime-state.json").write_text(
            json.dumps(
                {
                    "session_id": directory.name,
                    "snapshot_sequence": sequence,
                    "session_metadata": runtime_metadata,
                }
            )
        )
    payload = json.dumps(current).encode()
    (directory / "CURRENT").write_bytes(payload)
    return hashlib.sha256(payload).hexdigest()


def test_unified_projection_recovers_missing_and_stale_usage(tmp_path: Path) -> None:
    directory = unified_session(tmp_path, "recover")
    summary_path = directory / "listing-summary.json"
    summary = json.loads(summary_path.read_text())
    summary_path.unlink()
    adapter = MistralVibeAdapter()
    entry = summary["entry"]

    pointer = publish_unified_projection(
        directory, 7, 125, entry["session"], entry["metadata"]
    )
    first = adapter.collect([("local", tmp_path)])
    assert first.malformed_records == 0
    assert first.conversations[0]["total_tokens"] == 125
    spec = resolve_adapter_spec("mistral-vibe")
    assert spec is not None
    assert diagnose_provider(spec, tmp_path).status == "compatible"
    summary["entry"]["key"] = {"current_sha256": pointer}
    summary_path.write_text(json.dumps(summary))
    publish_unified_projection(directory, 12, 150, entry["session"], entry["metadata"])
    second = adapter.collect([("local", tmp_path)])
    assert second.malformed_records == 0
    assert second.conversations[0]["total_tokens"] == 150
    assert second.model_calls[0]["total_tokens"] == 150
    assert CANARY not in json.dumps(second.to_dict())

    engine = create_database_engine(tmp_path / "projection.sqlite")
    try:
        assert ingest_snapshot(engine, first).written == 1
        assert ingest_snapshot(engine, second).written == 1
        assert ingest_snapshot(engine, first).written == 0
        assert ingest_snapshot(engine, second).written == 0
        rows = read_table(engine, "conversations")
        assert [row["total_tokens"] for row in rows] == [150]
    finally:
        engine.dispose()


def test_parent_relationships_converge_across_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    other = tmp_path / "other"
    root = unified_session(source, "z-root")
    root_id = root.name
    valid = unified_session(
        source, "a-child", stored_metadata={"parent_session_id": root_id}
    )
    (valid / "listing-summary.json").unlink()
    publish_unified_projection(
        valid,
        7,
        125,
        {"id": valid.name},
        {"parent_session_id": root_id, "root_session_id": root_id, "title": CANARY},
    )
    unified_session(
        source,
        "foreign-root",
        stored_metadata={"parent_session_id": root_id, "root_session_id": "unrelated"},
    )
    unified_session(source, "first", stored_metadata={"parent_session_id": "second"})
    unified_session(source, "second", stored_metadata={"parent_session_id": "first"})
    unified_session(source, "self", stored_metadata={"parent_session_id": "self"})
    unified_session(
        source, "outside", stored_metadata={"parent_session_id": "elsewhere"}
    )
    unified_session(other, "elsewhere")
    unified_session(source, "absent", stored_metadata={"parent_session_id": "missing"})
    unified_session(
        source, "injected", stored_metadata={"parent_session_id": f"../{CANARY}"}
    )
    fork = unified_session(
        source,
        "fork",
        stored_metadata={"parent_session_id": root_id, "root_session_id": root_id},
    )
    summary = fork / "listing-summary.json"
    data = json.loads(summary.read_text())
    data["entry"]["identity"] = {
        "kind": "fork",
        "session_id": "fork",
        "root_session_id": root_id,
        "parent_session_id": root_id,
        "depth": 0,
    }
    summary.write_text(json.dumps(data))

    sources = [("local", source), ("archive", other)]
    adapter = MistralVibeAdapter()
    monkeypatch.setattr(mistral_vibe, "INCREMENTAL_CANDIDATES_PER_BATCH", 1)
    whole = adapter.collect(sources)
    batches = list(adapter.collect_incrementally(sources))
    assert sum(len(batch.snapshot.subagents) for batch in batches) == 1
    assert [
        (edge["parent_thread_id"], edge["child_thread_id"]) for edge in whole.subagents
    ] == [(root_id, valid.name)]
    assert len(whole.conversations) == len(whole.model_calls) == len(batches) == 11
    assert sum(row["total_tokens"] for row in whole.conversations) == 11 * 125
    assert sum(row["total_tokens"] for row in whole.model_calls) == 11 * 125
    assert CANARY not in json.dumps(whole.to_dict())

    single = create_database_engine(tmp_path / "whole.sqlite")
    batched = create_database_engine(tmp_path / "batched.sqlite")
    try:
        ingest_snapshot(single, whole)
        assert ingest_snapshot(single, whole).written == 0
        for batch in batches:
            assert (
                ingest_snapshot(
                    batched, batch.snapshot, authoritative_subagent_scopes=frozenset()
                ).written
                == 1
            )
        for batch in batches:
            assert (
                ingest_snapshot(
                    batched, batch.snapshot, authoritative_subagent_scopes=frozenset()
                ).written
                == 0
            )
        for table in ("conversations", "model_calls", "subagents"):
            assert read_table(single, table) == read_table(batched, table)
    finally:
        single.dispose()
        batched.dispose()


def test_parent_lookup_has_a_separate_batch_read_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = unified_session(tmp_path, "z-root")
    child = unified_session(
        tmp_path, "a-child", stored_metadata={"parent_session_id": root.name}
    )
    sibling = unified_session(tmp_path, "c-standalone")
    allowance = max(
        (directory / "listing-summary.json").stat().st_size
        for directory in (root, child, sibling)
    )
    monkeypatch.setattr(mistral_vibe, "INCREMENTAL_CANDIDATES_PER_BATCH", 1)
    monkeypatch.setattr(_shared, "MAX_PROVIDER_READ_BYTES", allowance)

    batches = list(MistralVibeAdapter().collect_incrementally([("local", tmp_path)]))
    assert [
        row["external_id"] for batch in batches for row in batch.snapshot.conversations
    ] == [child.name, sibling.name, root.name]
    assert [edge["parent_thread_id"] for edge in batches[0].snapshot.subagents] == [
        root.name
    ]


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"depth": 0},
        {"depth": True},
        {"session_id": CANARY},
        {"root_session_id": "foreign"},
        {"parent_session_id": "foreign"},
    ],
)
def test_unified_subagent_identity_must_agree_with_metadata(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    root = unified_session(
        tmp_path, "root", stored_metadata={"root_session_id": "root"}
    )
    summary = root / "listing-summary.json"
    data = json.loads(summary.read_text())
    data["entry"]["identity"] = {
        "kind": "root",
        "session_id": "root",
        "root_session_id": "root",
        "parent_session_id": None,
        "depth": 0,
    }
    summary.write_text(json.dumps(data))
    child = unified_session(
        tmp_path,
        "child",
        stored_metadata={"parent_session_id": "root", "root_session_id": "root"},
    )
    summary = child / "listing-summary.json"
    data = json.loads(summary.read_text())
    data["entry"]["identity"] = {
        "kind": "subagent",
        "session_id": "child",
        "root_session_id": "root",
        "parent_session_id": "root",
        "depth": 1,
        **overrides,
    }
    summary.write_text(json.dumps(data))

    snapshot = MistralVibeAdapter().collect([("local", tmp_path)])
    assert len(snapshot.conversations) == 2
    assert len(snapshot.subagents) == (0 if overrides else 1)
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_legacy_subagent_matches_the_complete_parent_id(tmp_path: Path) -> None:
    home = tmp_path / "legacy"
    root = session(home)
    root_id = "vibe-session-1"
    root.rename(root.with_name(f"session_20260827_100000_{root_id[:8]}"))
    child_home = tmp_path / "child"
    child = session(child_home)
    meta = child / "meta.json"
    data = json.loads(meta.read_text())
    data.update(session_id="test-child", parent_session_id=root_id)
    meta.write_text(json.dumps(data))
    child.rename(root.with_name("session_20260827_100100_test-chi"))

    snapshot = MistralVibeAdapter().collect([("local", home)])
    assert [
        (edge["parent_thread_id"], edge["child_thread_id"])
        for edge in snapshot.subagents
    ] == [(root_id, "test-child")]


def test_legacy_parent_prefix_collision_does_not_exhaust_child_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = tmp_path / "logs" / "session"
    records = [
        ("session_20260827_100000_child", "child", "shared00-parent"),
        ("session_20260827_100050_child2", "child2", "shared00-decoy"),
        ("session_20260827_100100_shared00", "shared00-decoy", None),
        ("session_20260827_100200_shared00", "shared00-parent", None),
    ]
    sizes = []
    for folder, session_id, parent_id in records:
        directory = sessions / folder
        directory.mkdir(parents=True)
        document = json.dumps(
            {"session_id": session_id, "parent_session_id": parent_id}
        )
        sizes.append(len(document.encode()))
        (directory / "meta.json").write_text(document)
        (directory / "messages.jsonl").touch()
    adapter = MistralVibeAdapter()
    sources = [("fixture", tmp_path)]
    expected = adapter.collect(sources)
    monkeypatch.setattr(mistral_vibe, "INCREMENTAL_CANDIDATES_PER_BATCH", 1)
    monkeypatch.setattr(_shared, "MAX_PROVIDER_READ_BYTES", max(sizes))

    batches = list(adapter.collect_incrementally(sources))
    assert sum(len(batch.snapshot.conversations) for batch in batches) == 4
    assert [edge for batch in batches for edge in batch.snapshot.subagents] == (
        expected.subagents
    )
    assert [edge["parent_thread_id"] for edge in expected.subagents] == [
        "shared00-parent",
        "shared00-decoy",
    ]


@pytest.mark.parametrize("batch_size", [1, 2])
def test_legacy_parent_read_limit_keeps_usage_and_converges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    batch_size: int,
) -> None:
    sessions = tmp_path / "logs" / "session"
    records = [
        ("session_20260827_100000_absent", "absent", "missing", 7),
        ("session_20260827_100010_limited", "limited", "shared00-parent", 11),
        ("session_20260827_100020_verified", "verified", "shared00-decoy", 13),
        ("session_20260827_100030_other", "other", "other000-parent", 23),
        ("session_20260827_100040_late", "late", "missing2", 31),
        ("session_20260827_100050_retry", "retry", "shared00-parent", 37),
        ("session_20260827_100100_shared00", "shared00-decoy", None, 17),
        ("session_20260827_100200_shared00", "shared00-parent", None, 19),
        ("session_20260827_100300_other000", "other000-parent", None, 29),
    ]
    for folder, session_id, parent_id, usage in records:
        directory = sessions / folder
        directory.mkdir(parents=True)
        metadata = {
            "session_id": session_id,
            "parent_session_id": parent_id,
            "title": CANARY,
            "stats": {"session_completion_tokens": usage},
        }
        (directory / "meta.json").write_text(json.dumps(metadata))
        (directory / "messages.jsonl").write_text('{"role":"assistant"}\n')
    decoy = sessions / "session_20260827_100100_shared00" / "meta.json"
    monkeypatch.setattr(
        mistral_vibe, "_MAX_LEGACY_PARENT_BYTES", decoy.stat().st_size + 3
    )
    monkeypatch.setattr(mistral_vibe, "INCREMENTAL_CANDIDATES_PER_BATCH", batch_size)
    adapter = MistralVibeAdapter()
    sources = [("fixture", tmp_path)]

    whole = adapter.collect(sources)
    assert [record.getMessage() for record in caplog.records] == [
        "mistral_vibe_legacy_parent_lookup missing=2 limit_reached=3"
    ]
    caplog.clear()
    batches = list(adapter.collect_incrementally(sources))
    for counter, expected in (("missing", 2), ("limit_reached", 3)):
        assert (
            sum(
                int(record.getMessage().split(f"{counter}=")[1].split()[0])
                for record in caplog.records
            )
            == expected
        )
    for table in ("conversations", "model_calls", "subagents"):
        rows = [row for batch in batches for row in getattr(batch.snapshot, table)]
        assert sorted(rows, key=lambda row: row["id"]) == sorted(
            getattr(whole, table), key=lambda row: row["id"]
        )
    assert len(whole.conversations) == 9
    assert sum(row["total_tokens"] for row in whole.conversations) == 187
    assert sum(row["total_tokens"] for row in whole.model_calls) == 187
    assert [edge["parent_thread_id"] for edge in whole.subagents] == ["shared00-decoy"]
    assert whole.malformed_records == 0
    assert CANARY not in caplog.text
    assert str(tmp_path) not in caplog.text
    assert CANARY not in json.dumps(whole.to_dict())


@pytest.mark.parametrize("later_candidate", [False, True])
def test_legacy_parent_file_limit_is_distinct_from_lookup_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, later_candidate: bool
) -> None:
    directory = tmp_path / "session_20260827_100000_parent"
    directory.mkdir()
    (directory / "meta.json").write_bytes(b"12345")
    candidates = [directory]
    if later_candidate:
        later = tmp_path / "session_20260827_100100_parent"
        later.mkdir()
        (later / "meta.json").write_bytes(b"{}")
        candidates.append(later)
    monkeypatch.setattr(mistral_vibe, "MAX_PROVIDER_JSON_BYTES", 4)
    monkeypatch.setattr(mistral_vibe, "_MAX_LEGACY_PARENT_BYTES", 5)
    lookup = mistral_vibe._LegacyParents(candidates)

    assert lookup.find("parent") == (None, later_candidate)
    assert lookup.find("parent") == (None, later_candidate)


def test_unified_ingestion_replaces_summary_after_journal_append(
    tmp_path: Path,
) -> None:
    directory = unified_session(tmp_path, "same-generation")
    summary_path = directory / "listing-summary.json"
    summary = json.loads(summary_path.read_text())
    entry = summary["entry"]
    pointer = publish_unified_projection(
        directory, 7, 125, entry["session"], entry["metadata"]
    )
    current_path = directory / "CURRENT"
    current_path.write_bytes(current_path.read_bytes() + b"\n")
    journal_path = directory / "journal" / "0000000000000008.jsonl"
    journal_path.parent.mkdir()
    journal_path.write_text(json.dumps({"sequence": 8, "payload": CANARY}) + "\n")
    entry["key"] = {
        "current_sha256": pointer,
        "journal_path": "journal/0000000000000008.jsonl",
        "journal_size": journal_path.stat().st_size,
    }
    summary_path.write_text(json.dumps(summary))
    sources = [("local", tmp_path)]
    adapter = MistralVibeAdapter()
    first = adapter.collect(sources)

    with journal_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"sequence": 9, "payload": CANARY}) + "\n")
    assert adapter.collect(sources).to_dict() == first.to_dict()
    entry["key"]["journal_size"] = journal_path.stat().st_size
    entry["session"]["tokenUsage"].update(inputTokens=125, totalTokens=150)
    summary_path.write_text(json.dumps(summary))
    second = adapter.collect(sources)

    engine = create_database_engine(tmp_path / "journal.sqlite")
    try:
        assert ingest_snapshot(engine, first).written == 1
        assert ingest_snapshot(engine, second).written == 1
        assert ingest_snapshot(engine, first).written == 0
        assert [row["total_tokens"] for row in read_table(engine, "conversations")] == [
            150
        ]
    finally:
        engine.dispose()
    assert (
        second.conversations[0]["event_count"] > first.conversations[0]["event_count"]
    )
    assert CANARY not in json.dumps(second.to_dict())


@pytest.mark.parametrize(
    ("case", "journal_records"),
    [
        ("long-line", 1),
        ("partial-tail", 1),
        ("oversized-prefix", 0),
        ("symlink", 0),
        ("permission-error", 0),
    ],
)
def test_unified_summary_counts_complete_bounded_journal_records(
    tmp_path: Path, case: str, journal_records: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = unified_session(tmp_path, "journal-prefix")
    current = b'{"session_id":"journal-prefix","snapshot_sequence":7}'
    (directory / "CURRENT").write_bytes(current + b"\n")
    journal_path = directory / "journal" / "0000000000000008.jsonl"
    journal_path.parent.mkdir()
    line = json.dumps({"payload": CANARY}).encode() + b"\n"
    if case == "symlink":
        other_file = tmp_path / "outside-journal"
        other_file.write_bytes(line)
        journal_path.symlink_to(other_file)
    elif case == "long-line":
        journal_path.write_bytes(
            json.dumps(
                {"payload": CANARY + "x" * MAX_PROVIDER_JSONL_LINE_BYTES}
            ).encode()
            + b"\n"
        )
    elif case == "partial-tail":
        journal_path.write_bytes(line + b'{"payload":')
    else:
        journal_path.write_bytes(line)
    if case == "permission-error":

        def unreadable_prefix(*_args: Any, **_kwargs: Any) -> None:
            raise PermissionError

        monkeypatch.setattr(
            "cli_consumption.adapters.mistral_vibe.iter_bounded_prefix_bytes",
            unreadable_prefix,
        )
    journal_size = (
        MAX_PROVIDER_JSONL_BYTES + 1
        if case == "oversized-prefix"
        else journal_path.stat().st_size
    )
    summary_path = directory / "listing-summary.json"
    summary = json.loads(summary_path.read_text())
    summary["entry"]["key"] = {
        "current_sha256": hashlib.sha256(current).hexdigest(),
        "journal_path": "journal/0000000000000008.jsonl",
        "journal_size": journal_size,
    }
    summary_path.write_text(json.dumps(summary))

    snapshot = MistralVibeAdapter().collect([("local", tmp_path)])
    assert snapshot.conversations[0]["event_count"] == 8 + journal_records
    assert snapshot.conversations[0]["total_tokens"] == 125
    assert snapshot.malformed_records == int(case == "symlink")
    assert CANARY not in json.dumps(snapshot.to_dict())


@pytest.mark.parametrize(("hash_suffix", "total"), [(b"", 125), (b"\n", 150)])
def test_unified_summary_hash_excludes_current_newline(
    tmp_path: Path, hash_suffix: bytes, total: int
) -> None:
    directory = unified_session(tmp_path, "pointer")
    summary_path = directory / "listing-summary.json"
    summary = json.loads(summary_path.read_text())
    entry = summary["entry"]
    publish_unified_projection(directory, 7, 150, entry["session"], entry["metadata"])
    current_path = directory / "CURRENT"
    current = json.dumps(
        json.loads(current_path.read_bytes()), sort_keys=True, separators=(",", ":")
    ).encode()
    current_path.write_bytes(current + b"\n")
    entry["key"] = {"current_sha256": hashlib.sha256(current + hash_suffix).hexdigest()}
    summary_path.write_text(json.dumps(summary))

    snapshot = MistralVibeAdapter().collect([("local", tmp_path)])
    assert snapshot.conversations[0]["total_tokens"] == total
    assert snapshot.malformed_records == 0


def test_unified_stale_summary_uses_later_projection_end_time(tmp_path: Path) -> None:
    directory = unified_session(tmp_path, "resumed", config={"model_name": "old-model"})
    entry = json.loads((directory / "listing-summary.json").read_text())["entry"]
    entry["session"]["updatedAt"] = 1795166520000
    publish_unified_projection(directory, 12, 150, entry["session"], entry["metadata"])

    snapshot = MistralVibeAdapter().collect([("local", tmp_path)])

    assert snapshot.conversations[0]["ended_at"] == "2026-11-20T09:22:00+00:00"


def test_unified_stale_summary_uses_current_projection_metadata(tmp_path: Path) -> None:
    directory = unified_session(tmp_path, "recover", config={"model_name": "old-model"})
    summary_path = directory / "listing-summary.json"
    summary = json.loads(summary_path.read_text())
    entry = summary["entry"]
    entry["key"] = {
        "current_sha256": publish_unified_projection(
            directory, 7, 125, entry["session"], entry["metadata"]
        )
    }
    summary_path.write_text(json.dumps(summary))
    publish_unified_projection(
        directory,
        12,
        150,
        entry["session"],
        {"active_model": "current-model", "cwd": "/srv/work/current", "title": CANARY},
    )

    snapshot = MistralVibeAdapter().collect(
        [("local", tmp_path)],
        [("old", "/srv/work/acme"), ("current", "/srv/work/current")],
    )
    assert snapshot.conversations[0]["total_tokens"] == 150
    assert snapshot.conversations[0]["project"] == "current"
    assert snapshot.model_calls[0]["model"] == "current-model"
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_unified_projection_skips_usage_without_import_metadata(tmp_path: Path) -> None:
    directory = unified_session(
        tmp_path,
        "external",
        config={},
        stored_metadata={
            "external_import": {"harness": "codex", "session_id": "external-session"}
        },
    )
    summary_path = directory / "listing-summary.json"
    entry = json.loads(summary_path.read_text())["entry"]
    publish_unified_projection(directory, 7, 125, entry["session"])
    summary_path.unlink()

    snapshot = MistralVibeAdapter().collect([("local", tmp_path)])
    assert not snapshot.conversations
    assert not snapshot.model_calls


@pytest.mark.parametrize("summary", [None, "{", "{}", "[]"])
def test_unified_missing_or_malformed_summary_keeps_metadata(
    tmp_path: Path, summary: str | None
) -> None:
    path = unified_session(tmp_path, "partial", config={}) / "listing-summary.json"
    if summary is None:
        path.unlink()
    else:
        path.write_text(summary)
    snapshot = MistralVibeAdapter().collect([("local", tmp_path)])
    assert snapshot.malformed_records == 1
    assert snapshot.conversations[0]["id"] == "mistral-vibe:partial"
    assert snapshot.conversations[0]["total_tokens"] == 0
    assert not snapshot.model_calls


def test_unified_bounds_invalid_token_counters(tmp_path: Path) -> None:
    path = unified_session(tmp_path, "bad-usage") / "listing-summary.json"
    summary = json.loads(path.read_text())
    summary["entry"]["session"]["tokenUsage"] = {
        "inputTokens": 10,
        "cachedInputTokens": 99,
        "outputTokens": -5,
        "totalTokens": CANARY,
    }
    path.write_text(json.dumps(summary))
    snapshot = MistralVibeAdapter().collect([("local", tmp_path)])
    assert snapshot.conversations[0]["cached_input_tokens"] == 10
    assert snapshot.conversations[0]["output_tokens"] == 0
    assert snapshot.conversations[0]["total_tokens"] == 10
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_collects_session_aggregate_usage_turns_tools_and_compactions(
    tmp_path: Path,
) -> None:
    home = tmp_path / "vibe"
    session(home)

    snapshot = MistralVibeAdapter().collect(
        [("laptop", home)], [("acme", "/srv/work/acme")]
    )

    conversation = snapshot.conversations[0]
    assert conversation["id"] == "mistral-vibe:vibe-session-1"
    assert conversation["project"] == "acme"
    assert conversation["project_source"] == "mapping"
    assert conversation["models"] == ["devstral-medium-latest"]
    assert conversation["iterations"] == 2
    assert conversation["model_calls"] == 3
    assert conversation["tool_calls"] == 1
    assert conversation["compactions"] == 1
    assert conversation["duration_seconds"] == 300
    assert conversation["input_tokens"] == 100
    assert conversation["uncached_input_tokens"] == 60
    assert conversation["cached_input_tokens"] == 40
    assert conversation["output_tokens"] == 20
    assert conversation["visible_output_tokens"] == 20
    assert conversation["total_tokens"] == 120
    assert [turn["status"] for turn in snapshot.turns] == [
        "completed",
        "completed",
    ]
    assert [turn["model_calls"] for turn in snapshot.turns] == [2, 1]
    assert [call["turn_id"] for call in snapshot.model_calls] == [
        snapshot.turns[0]["id"],
        snapshot.turns[0]["id"],
        snapshot.turns[1]["id"],
    ]
    assert [call["id"] for call in snapshot.model_calls] == [
        "mistral-vibe:vibe-session-1:model:1",
        "mistral-vibe:vibe-session-1:model:2",
        "mistral-vibe:vibe-session-1:model:3",
    ]
    assert all(call["total_tokens"] == 0 for call in snapshot.model_calls[:-1])
    assert snapshot.model_calls[-1]["total_tokens"] == 120
    assert sum(call["total_tokens"] for call in snapshot.model_calls) == 120
    assert snapshot.tool_calls[0]["tool_name"] == "bash"
    assert snapshot.compaction_events[0]["turn_id"] == snapshot.turns[0]["id"]
    assert all(setting["model"] is None for setting in snapshot.turn_settings)
    assert snapshot.malformed_records == 1
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_deduplicates_and_tolerates_malformed_or_partial_sessions(
    tmp_path: Path,
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    session(first)
    path = session(second, extra=True) / "messages.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write("not-json\n[]\n")

    snapshot = MistralVibeAdapter().collect([("desktop", first), ("laptop", second)])

    assert snapshot.duplicate_conversations == 1
    # Both copies count their malformed records, as they would in separate batches.
    assert snapshot.malformed_records == 4
    assert snapshot.conversations[0]["source_machine"] == "laptop"
    assert snapshot.conversations[0]["model_calls"] == 4
    assert len(snapshot.model_calls) == 4
    assert CANARY not in json.dumps(snapshot.to_dict())
    assert (
        snapshot.to_dict()
        == MistralVibeAdapter()
        .collect([("desktop", first), ("laptop", second)])
        .to_dict()
    )

    partial = tmp_path / "partial"
    partial_dir = partial / "logs" / "session" / "session_partial"
    partial_dir.mkdir(parents=True)
    (partial_dir / "meta.json").write_text(
        json.dumps(
            {
                "session_id": "partial-session",
                "start_time": "2026-08-27T11:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    partial_snapshot = MistralVibeAdapter().collect([("machine", partial)])
    assert partial_snapshot.malformed_records == 1
    assert partial_snapshot.conversations[0]["model_calls"] == 0

    with pytest.raises(ValueError, match="Missing Mistral Vibe session log directory"):
        MistralVibeAdapter().collect([("machine", tmp_path / "missing")])


def test_privacy_canary_is_absent_and_ingestion_is_idempotent(tmp_path: Path) -> None:
    home = tmp_path / "vibe"
    session(home)
    unified_session(home, "new", stored_metadata={"parent_session_id": "root"})
    unified_session(home, "root", config={})
    snapshot = MistralVibeAdapter().collect([("machine", home)])
    assert CANARY not in json.dumps(snapshot.to_dict())

    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        first = ingest_snapshot(engine, snapshot)
        second = ingest_snapshot(engine, snapshot)
        assert (first.written, first.skipped) == (3, 0)
        assert (second.written, second.skipped) == (0, 3)
        rows = {name: read_table(engine, name) for name in TABLES}
        assert len(rows["subagents"]) == 1
        assert CANARY not in json.dumps(rows)
        output = tmp_path / "reports"
        paths = export_csv(engine, output)
        dashboard = output / "dashboard.html"
        generate_dashboard(engine, dashboard)
        assert all(CANARY not in path.read_text() for path in paths)
        assert CANARY not in dashboard.read_text()
    finally:
        engine.dispose()
