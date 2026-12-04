"""Bounded batches for ``sync`` and ``snapshot create`` and batched diagnostics."""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from sqlalchemy.engine import Engine
from starlette.testclient import TestClient
from storage_helpers import postgresql_engine, read_table
from test_claude_adapter import _agent_events, _write_jsonl
from test_incremental_collection import (
    CANARY,
    _claude_sessions,
    _claude_store,
    _session_events,
    _tables,
)
from test_snapshot_files import _keys
from typer.testing import CliRunner

import cli_consumption.adapters.claude as claude_module
import cli_consumption.adapters.codex as codex_module
import cli_consumption.api as api_module
import cli_consumption.snapshot_files as snapshot_files_module
from cli_consumption.adapters._shared import ProviderDataLimitError
from cli_consumption.adapters.claude import ClaudeAdapter
from cli_consumption.adapters.codex import CodexAdapter
from cli_consumption.adapters.registry import (
    LocalSources,
    diagnose_provider,
    resolve_adapter_spec,
)
from cli_consumption.api import create_app
from cli_consumption.cli import app
from cli_consumption.models import Snapshot, SnapshotValidationError
from cli_consumption.snapshot_files import part_path, snapshot_input_files
from cli_consumption.snapshot_split import encoded_size, split_partial_snapshot
from cli_consumption.storage import create_database_engine, ingest_snapshot
from cli_consumption.sync import SyncClient, request_size

runner = CliRunner()
REAL_SYNC_CLIENT = SyncClient


@pytest.fixture(params=["sqlite", "postgresql"])
def central(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Engine]:
    """The receiving collector database, on both supported backends."""
    if request.param == "postgresql":
        with postgresql_engine() as engine:
            yield engine
    else:
        engine = create_database_engine(tmp_path / "central.sqlite")
        try:
            yield engine
        finally:
            engine.dispose()


class RecordingTransport:
    """Pass requests to the local test collector and record request sizes."""

    def __init__(self, transport: TestClient, fail_after: int | None = None) -> None:
        self.transport = transport
        self.fail_after = fail_after
        self.sizes: list[int] = []

    def get(self, *args: Any, **kwargs: Any) -> httpx.Response:
        return self.transport.get(*args, **kwargs)

    def post(self, url: str, *, content: bytes, headers: dict[str, str]):
        if self.fail_after is not None and len(self.sizes) >= self.fail_after:
            raise RuntimeError(f"collector refused {CANARY}")
        self.sizes.append(len(content))
        return self.transport.post(url, content=content, headers=headers)

    def close(self) -> None:
        return None


@contextmanager
def local_collector(
    monkeypatch: pytest.MonkeyPatch, engine: Engine, *, fail_after: int | None = None
) -> Iterator[RecordingTransport]:
    """Route ``sync`` to an in-process collector backed by a test database."""
    with TestClient(create_app(engine, "test-token")) as transport:
        recorder = RecordingTransport(transport, fail_after)

        def factory(endpoint: str, *_args: object, **_kwargs: object) -> SyncClient:
            return REAL_SYNC_CLIENT(
                endpoint,
                "test-token",
                allow_insecure=True,
                client=cast(httpx.Client, recorder),
            )

        monkeypatch.setattr("cli_consumption.sync.SyncClient", factory)
        yield recorder


def _batched_claude_store(home: Path) -> Path:
    """Three bounded batches: two sessions, then one session with its subagent."""
    _claude_sessions(home, 2)
    project = home / "projects" / "p"
    _write_jsonl(project / "z.jsonl", _session_events("z", "m-z"))
    nested = project / "z" / "subagents"
    _write_jsonl(nested / "agent-a.jsonl", _agent_events("a", "m-a", session_id="z"))
    (nested / "agent-a.meta.json").write_text(
        json.dumps({"agentType": "Explore", "description": CANARY}), encoding="utf-8"
    )
    return home


def _limit_claude_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cli_consumption.adapters._shared.MAX_PROVIDER_CANDIDATES", 3)
    monkeypatch.setattr(claude_module, "INCREMENTAL_CANDIDATES_PER_BATCH", 1)


def _sync(*arguments: str):
    return runner.invoke(
        app,
        ["sync", "--endpoint", "http://testserver", "--provider", "claude", *arguments],
    )


def _collect_reference(tmp_path: Path, home: Path) -> dict[str, list[dict[str, Any]]]:
    database = tmp_path / "reference.sqlite"
    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "claude",
            "--source",
            f"desktop={home}",
            "--database",
            str(database),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["incremental_trigger"] == "automatic"
    engine = create_database_engine(database)
    try:
        return _tables(engine)
    finally:
        engine.dispose()


def _sync_outcome(result) -> dict[str, Any]:
    payload = json.loads(result.stdout)
    [outcome] = payload["synchronizations"]
    return outcome


def test_sync_overrun_sends_bounded_batches_that_converge_with_collect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, central: Engine
) -> None:
    home = _batched_claude_store(tmp_path / "PRIVATE_PATH_CANARY")
    _limit_claude_batches(monkeypatch)
    reference = _collect_reference(tmp_path, home)

    with local_collector(monkeypatch, central) as recorder:
        first = _sync("--source", f"desktop={home}", "--json")
        sent = len(recorder.sizes)
        replay = _sync("--source", f"desktop={home}", "--json")
        human = _sync("--source", f"desktop={home}")

    assert first.exit_code == replay.exit_code == human.exit_code == 0, first.output
    payload = json.loads(first.stdout)
    assert payload["complete"] is True
    assert payload["incremental"] is True
    assert payload["incremental_trigger"] == "automatic"
    assert _sync_outcome(first) == {
        "provider": "claude",
        "status": "succeeded",
        "batched": True,
        "batches": 3,
        "requests": 3,
        "received": 4,
        "written": 4,
        "skipped": 0,
        "malformed": 0,
        "batch_duplicates": 0,
        "oversized": 0,
    }
    assert sent == 3
    assert _tables(central) == reference
    assert len(read_table(central, "subagents")) == 1
    assert CANARY not in json.dumps(_tables(central), default=str)
    assert "PRIVATE_PATH_CANARY" not in json.dumps(_tables(central), default=str)
    repeated = _sync_outcome(replay)
    assert (repeated["written"], repeated["skipped"]) == (0, 4)
    assert _tables(central) == reference
    assert "sending bounded batches: claude." in human.stdout
    assert "Remote ingestion claude: 3 batches, 0 written, 4 unchanged" in human.stdout
    for result in (first, replay, human):
        assert "PRIVATE_PATH_CANARY" not in result.output
        assert str(tmp_path) not in result.output
        assert CANARY not in result.output


def test_sync_splits_batches_to_the_advertised_request_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _claude_sessions(tmp_path / "claude", 4)
    # One forced batch holds all four sessions; the collector accepts small bodies.
    monkeypatch.setattr(api_module, "MAX_REQUEST_BYTES", 4_096)
    engine = create_database_engine(tmp_path / "central.sqlite")
    reference = _collect_reference_forced(tmp_path, home)
    try:
        with local_collector(monkeypatch, engine) as recorder:
            result = _sync("--source", f"desktop={home}", "--incremental", "--json")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["incremental_trigger"] == "requested"
        outcome = _sync_outcome(result)
        assert outcome["batches"] == 1
        assert outcome["requests"] == len(recorder.sizes) > 1
        assert outcome["written"] == 4
        assert max(recorder.sizes) <= 4_096
        assert _tables(engine) == reference
    finally:
        engine.dispose()


def _collect_reference_forced(
    tmp_path: Path, home: Path
) -> dict[str, list[dict[str, Any]]]:
    database = tmp_path / "forced.sqlite"
    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "claude",
            "--source",
            f"desktop={home}",
            "--database",
            str(database),
            "--incremental",
        ],
    )
    assert result.exit_code == 0, result.output
    engine = create_database_engine(database)
    try:
        return _tables(engine)
    finally:
        engine.dispose()


def test_sync_resumes_safely_after_a_failed_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _batched_claude_store(tmp_path / "claude")
    _limit_claude_batches(monkeypatch)
    reference = _collect_reference(tmp_path, home)
    engine = create_database_engine(tmp_path / "central.sqlite")
    try:
        with local_collector(monkeypatch, engine, fail_after=1):
            failed = _sync("--source", f"desktop={home}", "--json")
        with local_collector(monkeypatch, engine, fail_after=1):
            # The first batch is now unchanged; the second request fails.
            human = _sync("--source", f"desktop={home}")
        assert failed.exit_code == human.exit_code == 2
        payload = json.loads(failed.stdout)
        assert payload["complete"] is False
        outcome = _sync_outcome(failed)
        assert outcome["status"] == "failed"
        assert outcome["error"] == {"code": "remote_sync_failed"}
        assert (outcome["batches"], outcome["written"]) == (1, 1)
        assert "failed after 1 batch(es); rerun is safe." in human.stderr
        assert CANARY not in failed.output + human.output
        assert len(read_table(engine, "conversations")) == 1

        with local_collector(monkeypatch, engine):
            resumed = _sync("--source", f"desktop={home}", "--json")
        assert resumed.exit_code == 0, resumed.output
        outcome = _sync_outcome(resumed)
        assert (outcome["written"], outcome["skipped"]) == (3, 1)
        assert _tables(engine) == reference
    finally:
        engine.dispose()


def test_strict_batched_sync_refuses_malformed_records_before_sending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _batched_claude_store(tmp_path / "claude")
    with (home / "projects" / "p" / "s1.jsonl").open("a", encoding="utf-8") as handle:
        handle.write("PROMPT_SECRET_CANARY\n")
    _limit_claude_batches(monkeypatch)
    engine = create_database_engine(tmp_path / "central.sqlite")
    try:
        with local_collector(monkeypatch, engine) as recorder:
            result = _sync("--source", f"desktop={home}", "--strict", "--json")
        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        assert payload["error"] == {"code": "malformed_records"}
        assert payload["complete"] is False
        assert recorder.sizes == []
        assert read_table(engine, "conversations") == []
        assert "PROMPT_SECRET_CANARY" not in result.output
    finally:
        engine.dispose()


def test_sync_without_batches_keeps_the_all_or_nothing_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _batched_claude_store(tmp_path / "claude")
    _limit_claude_batches(monkeypatch)
    engine = create_database_engine(tmp_path / "central.sqlite")
    try:
        with local_collector(monkeypatch, engine) as recorder:
            refused = _sync("--source", f"desktop={home}", "--no-incremental")
        assert refused.exit_code == 2
        assert "Omit --no-incremental to collect it in bounded batches." in (
            refused.stderr
        )
        assert recorder.sizes == []
    finally:
        engine.dispose()


def _oversized_codex_store(
    monkeypatch: pytest.MonkeyPatch, home: Path, rollout_factory
) -> Path:
    """Two Codex rollouts, one of which exceeds the per-file size limit."""
    rollout_factory(home, "small")
    rollout_factory(home, "huge")
    original = codex_module.iter_bounded_jsonl_bytes

    def bounded(path: Path, *args: Any, **kwargs: Any) -> Iterator[bytes]:
        if path.name.startswith("huge"):
            raise ProviderDataLimitError("provider_file_too_large")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(codex_module, "iter_bounded_jsonl_bytes", bounded)
    return home


def _codex(*arguments: str):
    return runner.invoke(app, [*arguments, "--provider", "codex"])


def test_one_oversized_file_is_skipped_counted_and_never_hides_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rollout_factory
) -> None:
    home = _oversized_codex_store(monkeypatch, tmp_path / "codex", rollout_factory)
    database = tmp_path / "usage.sqlite"
    common = ["--source", f"laptop={home}", "--database", str(database)]

    result = _codex("collect", *common, "--json")
    human = _codex("collect", *common)
    refused = _codex(
        "collect",
        "--source",
        f"laptop={home}",
        "--database",
        str(tmp_path / "refused.sqlite"),
        "--no-incremental",
    )
    strict = _codex(
        "collect",
        "--source",
        f"laptop={home}",
        "--database",
        str(tmp_path / "strict.sqlite"),
        "--strict",
        "--json",
    )

    assert result.exit_code == human.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["incremental_trigger"] == "automatic"
    [ingestion] = payload["ingestions"]
    assert ingestion["oversized"] == 1
    assert ingestion["written"] == 1
    engine = create_database_engine(database)
    try:
        assert [row["external_id"] for row in read_table(engine, "conversations")] == [
            "small"
        ]
    finally:
        engine.dispose()
    assert "1 oversized" in human.stdout
    assert refused.exit_code == 2
    assert "Omit --no-incremental" in refused.stderr
    assert not (tmp_path / "refused.sqlite").exists()
    assert strict.exit_code == 2
    assert json.loads(strict.stdout)["error"] == {
        "code": "provider_limit_exceeded",
        "provider": "codex",
    }
    assert not (tmp_path / "strict.sqlite").exists()
    for output in (result.output, human.output, refused.output, strict.output):
        assert str(tmp_path) not in output
        assert "secret value" not in output


def test_sync_and_snapshot_skip_only_the_oversized_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rollout_factory
) -> None:
    home = _oversized_codex_store(monkeypatch, tmp_path / "codex", rollout_factory)
    private_key, public_key, _ = _keys(tmp_path)
    engine = create_database_engine(tmp_path / "central.sqlite")
    try:
        with local_collector(monkeypatch, engine):
            synced = runner.invoke(
                app,
                [
                    "sync",
                    "--endpoint",
                    "http://testserver",
                    "--provider",
                    "codex",
                    "--source",
                    f"laptop={home}",
                    "--json",
                ],
            )
        assert synced.exit_code == 0, synced.output
        outcome = _sync_outcome(synced)
        assert (outcome["oversized"], outcome["written"]) == (1, 1)
        assert len(read_table(engine, "conversations")) == 1
    finally:
        engine.dispose()

    output = tmp_path / "out" / "codex.snapshot"
    output.parent.mkdir()
    created = _codex(
        "snapshot",
        "create",
        "--signing-key",
        str(private_key),
        "--output",
        str(output),
        "--source",
        f"laptop={home}",
        "--json",
    )
    assert created.exit_code == 0, created.output
    assert json.loads(created.stdout) == {
        "files": 1,
        "incremental": True,
        "incremental_trigger": "automatic",
        "malformed": 0,
        "oversized": 1,
        "providers": ["codex"],
        "snapshots": 1,
    }
    ingested = runner.invoke(
        app,
        [
            "snapshot",
            "ingest",
            "--input",
            str(output),
            "--verification-key",
            str(public_key),
            "--database",
            str(tmp_path / "copy.sqlite"),
            "--json",
        ],
    )
    assert ingested.exit_code == 0, ingested.output
    assert json.loads(ingested.stdout)["ingestions"][0]["written"] == 1


def _snapshot_create(private_key: Path, output: Path, home: Path, *extra: str):
    return runner.invoke(
        app,
        [
            "snapshot",
            "create",
            "--provider",
            "claude",
            "--signing-key",
            str(private_key),
            "--output",
            str(output),
            "--source",
            f"desktop={home}",
            *extra,
        ],
    )


def _snapshot_ingest(public_key: Path, database: Path, *inputs: Path):
    arguments = ["snapshot", "ingest", "--verification-key", str(public_key)]
    for path in inputs:
        arguments += ["--input", str(path)]
    return runner.invoke(app, [*arguments, "--database", str(database), "--json"])


def test_snapshot_overrun_writes_numbered_parts_that_converge_with_collect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _batched_claude_store(tmp_path / "PRIVATE_PATH_CANARY")
    _limit_claude_batches(monkeypatch)
    reference = _collect_reference(tmp_path, home)
    private_key, public_key, _ = _keys(tmp_path)
    output = tmp_path / "out" / "usage.snapshot"
    output.parent.mkdir()
    # A stale single file and stale higher parts from earlier runs are replaced.
    output.write_bytes(b"stale")
    for number in (1, 2, 3, 4):
        part_path(output, number).write_bytes(b"stale")

    single = _snapshot_create(private_key, output, home, "--json")
    assert single.exit_code == 0, single.output
    assert json.loads(single.stdout) == {
        "files": 1,
        "incremental": True,
        "incremental_trigger": "automatic",
        "malformed": 0,
        "oversized": 0,
        "providers": ["claude"],
        "snapshots": 3,
    }
    assert output.is_file()
    assert not part_path(output, 1).exists()
    assert snapshot_input_files(output) == [output]

    monkeypatch.setattr(snapshot_files_module, "MAX_SNAPSHOTS", 2)
    split = _snapshot_create(private_key, output, home, "--json")
    human = _snapshot_create(private_key, output, home)
    assert split.exit_code == human.exit_code == 0, split.output
    assert json.loads(split.stdout)["files"] == 2
    assert "in 2 numbered part files." in human.stdout
    assert "usage.snapshot" not in human.stdout
    assert not output.exists()
    assert snapshot_input_files(output) == [part_path(output, 1), part_path(output, 2)]
    assert not part_path(output, 3).exists()
    assert sorted(path.name for path in output.parent.iterdir()) == [
        "usage.snapshot.part-0001",
        "usage.snapshot.part-0002",
    ]

    database = tmp_path / "copy.sqlite"
    first = _snapshot_ingest(public_key, database, output)
    replay = _snapshot_ingest(
        public_key, database, part_path(output, 1), part_path(output, 2)
    )
    assert first.exit_code == replay.exit_code == 0, first.output
    assert sum(row["written"] for row in json.loads(first.stdout)["ingestions"]) == 4
    assert all(row["written"] == 0 for row in json.loads(replay.stdout)["ingestions"])
    # Unchanged partial snapshots record no ingestion run, like collect batches.
    assert all(row["run_id"] is None for row in json.loads(replay.stdout)["ingestions"])
    engine = create_database_engine(database)
    try:
        assert _tables(engine) == reference
        runs = read_table(engine, "ingestion_runs")
        assert len(runs) == len(json.loads(first.stdout)["ingestions"])
    finally:
        engine.dispose()
    for result in (single, split, human, first, replay):
        assert "PRIVATE_PATH_CANARY" not in result.output
        assert CANARY not in result.output
    for path in output.parent.iterdir():
        assert CANARY.encode() not in path.read_bytes()


def test_one_tampered_or_missing_part_refuses_the_whole_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _batched_claude_store(tmp_path / "claude")
    _limit_claude_batches(monkeypatch)
    monkeypatch.setattr(snapshot_files_module, "MAX_SNAPSHOTS", 1)
    private_key, public_key, _ = _keys(tmp_path)
    output = tmp_path / "out" / "usage.snapshot"
    output.parent.mkdir()
    created = _snapshot_create(private_key, output, home, "--json")
    assert created.exit_code == 0, created.output
    assert json.loads(created.stdout)["files"] == 3

    tampered = part_path(output, 3)
    data = bytearray(tampered.read_bytes())
    data[-1] ^= 1
    tampered.write_bytes(bytes(data))
    database = tmp_path / "copy.sqlite"
    refused = _snapshot_ingest(public_key, database, output)
    assert refused.exit_code == 2
    assert json.loads(refused.stdout) == {
        "error": {"code": "snapshot_signature_invalid"}
    }
    assert not database.exists()

    missing = _snapshot_ingest(public_key, database, tmp_path / "out" / "absent")
    assert missing.exit_code == 2
    assert json.loads(missing.stdout)["error"] == {"code": "snapshot_file_invalid"}
    assert str(tmp_path) not in refused.output + missing.output
    with pytest.raises(snapshot_files_module.SnapshotFileError):
        snapshot_input_files(tmp_path / "out" / "absent")


def test_strict_batched_snapshot_refuses_malformed_records_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _batched_claude_store(tmp_path / "claude")
    with (home / "projects" / "p" / "s1.jsonl").open("a", encoding="utf-8") as handle:
        handle.write("PROMPT_SECRET_CANARY\n")
    _limit_claude_batches(monkeypatch)
    private_key, _, _ = _keys(tmp_path)
    output = tmp_path / "out" / "usage.snapshot"
    output.parent.mkdir()

    result = _snapshot_create(private_key, output, home, "--strict", "--json")

    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["code"] == "malformed_records"
    assert list(output.parent.iterdir()) == []
    assert "PROMPT_SECRET_CANARY" not in result.output


def _codex_store_with_graph(home: Path, rollout_factory, *, extra: bool) -> None:
    rollout_factory(home, extra_event=extra)
    with closing(sqlite3.connect(home / "state_5.sqlite")) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS thread_spawn_edges (
                parent_thread_id, child_thread_id, status
            );
            CREATE TABLE IF NOT EXISTS threads (
                id, created_at_ms, updated_at_ms, agent_role, tokens_used
            );
            DELETE FROM thread_spawn_edges;
            DELETE FROM threads;
            INSERT INTO thread_spawn_edges
            VALUES ('conversation-1', 'child', 'done');
            INSERT INTO threads VALUES ('child', 1, 2, 'worker', 3);
            """
        )
        connection.commit()


def test_partial_codex_batches_never_replace_a_stored_subagent_graph(
    tmp_path: Path, rollout_factory, central: Engine
) -> None:
    home = tmp_path / "codex"
    _codex_store_with_graph(home, rollout_factory, extra=False)
    complete = CodexAdapter().collect([("laptop", home)])
    assert complete.subagents
    ingest_snapshot(central, complete)
    stored = read_table(central, "subagents")
    assert len(stored) == 1

    _codex_store_with_graph(home, rollout_factory, extra=True)
    [batch] = CodexAdapter().collect_incrementally([("laptop", home)])
    assert batch.snapshot.subagents == []
    partial = Snapshot.from_dict(
        Snapshot(
            provider="codex",
            conversations=batch.snapshot.conversations,
            turns=batch.snapshot.turns,
            model_calls=batch.snapshot.model_calls,
            tool_calls=batch.snapshot.tool_calls,
            partial=True,
        ).to_dict()
    )
    result = ingest_snapshot(central, partial)

    assert result.written == 1
    assert read_table(central, "subagents") == stored
    events = read_table(central, "conversations")[0]["event_count"]
    assert events == batch.snapshot.conversations[0]["event_count"]


def test_partial_snapshot_contract_and_validation(
    tmp_path: Path, rollout_factory
) -> None:
    claude_home = tmp_path / "claude"
    _claude_store(claude_home)
    [claude_batch, *_] = ClaudeAdapter().collect_incrementally(
        [("desktop", claude_home)]
    )
    assert claude_batch.snapshot.subagents
    claude_partial = Snapshot.from_dict(
        {**claude_batch.snapshot.to_dict(), "partial": True}
    )
    assert claude_partial.partial is True
    assert claude_partial.to_dict()["partial"] is True
    assert "partial" not in claude_batch.snapshot.to_dict()
    assert Snapshot.from_dict(claude_partial.to_dict()) == claude_partial

    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        # Child-owned relationships travel with their child and remain accepted.
        assert ingest_snapshot(engine, claude_partial).written > 0
        with pytest.raises(SnapshotValidationError):
            ingest_snapshot(
                engine,
                claude_partial,
                authoritative_subagent_scopes=frozenset({("desktop", "x")}),
            )
        codex_home = tmp_path / "codex"
        _codex_store_with_graph(codex_home, rollout_factory, extra=False)
        codex = CodexAdapter().collect([("laptop", codex_home)])
        assert codex.subagents
        codex_partial = Snapshot.from_dict({**codex.to_dict(), "partial": True})
        # A scope-owned graph can only be replaced by a complete snapshot.
        with pytest.raises(SnapshotValidationError):
            ingest_snapshot(engine, codex_partial)
    finally:
        engine.dispose()

    with pytest.raises(SnapshotValidationError):
        Snapshot.from_dict({"schema_version": 5, "provider": "codex", "partial": 1})


def _tightest_bound(snapshot: Snapshot) -> int:
    """Return the smallest bound, in 64-byte steps, that holds every group."""
    for bound in range(64, 1_000_000, 64):
        try:
            split_partial_snapshot(snapshot, bound)
        except SnapshotValidationError:
            continue
        return bound
    raise AssertionError("no bound fits")


def test_split_parts_ingest_exactly_like_the_whole_batch(tmp_path: Path) -> None:
    home = tmp_path / "claude"
    _claude_store(home)
    snapshot = ClaudeAdapter().collect([("desktop", home)])
    snapshot.partial = True
    snapshot.malformed_records = 2
    snapshot.duplicate_conversations = 1
    complete = Snapshot.from_dict({**snapshot.to_dict(), "partial": False})

    assert split_partial_snapshot(complete, 1) == [complete]
    normalized = Snapshot.from_dict(snapshot.to_dict())
    assert split_partial_snapshot(snapshot, 10**9) == [normalized]
    bound = _tightest_bound(snapshot)
    parts = split_partial_snapshot(snapshot, bound)

    assert 1 < len(parts) <= len({row["external_id"] for row in snapshot.conversations})
    assert all(
        len(json.dumps(part.to_dict(), separators=(",", ":"))) <= bound
        for part in parts
    )
    assert all(part.partial for part in parts)
    assert [part.malformed_records for part in parts] == [2] + [0] * (len(parts) - 1)
    assert sum(part.duplicate_conversations for part in parts) == 1
    for name in ("conversations", "turns", "model_calls", "tool_calls", "subagents"):
        merged = [row for part in parts for row in getattr(part, name)]
        assert sorted(merged, key=lambda row: row["id"]) == sorted(
            getattr(normalized, name), key=lambda row: row["id"]
        )
    whole_engine = create_database_engine(tmp_path / "whole.sqlite")
    parts_engine = create_database_engine(tmp_path / "parts.sqlite")
    try:
        ingest_snapshot(whole_engine, snapshot)
        for part in parts:
            ingest_snapshot(parts_engine, Snapshot.from_dict(part.to_dict()))
        assert _tables(parts_engine) == _tables(whole_engine)
    finally:
        whole_engine.dispose()
        parts_engine.dispose()


def test_diagnostics_report_only_data_that_batched_collection_loses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rollout_factory
) -> None:
    claude = resolve_adapter_spec("claude")
    codex = resolve_adapter_spec("codex")
    assert claude is not None and codex is not None

    overflowing = _claude_sessions(tmp_path / "claude", 4)
    monkeypatch.setattr("cli_consumption.adapters._shared.MAX_PROVIDER_CANDIDATES", 2)
    diagnostic = diagnose_provider(claude, overflowing)
    assert (diagnostic.status, diagnostic.issues) == ("compatible", ())
    assert diagnostic.to_dict()["issues"] == []

    malformed = _claude_sessions(tmp_path / "malformed", 4)
    with (malformed / "projects" / "p" / "s3.jsonl").open("a") as handle:
        handle.write(f"{CANARY}\n")
    diagnostic = diagnose_provider(claude, malformed)
    assert (diagnostic.status, diagnostic.issues) == (
        "degraded",
        ("malformed-records",),
    )
    assert CANARY not in json.dumps(diagnostic.to_dict())

    codex_home = _oversized_codex_store(
        monkeypatch, tmp_path / "codex", rollout_factory
    )
    diagnostic = diagnose_provider(codex, codex_home)
    assert (diagnostic.status, diagnostic.issues) == ("oversized", ("oversized-file",))

    with (codex_home / "sessions" / "small.jsonl").open("a") as handle:
        handle.write("not-json\n")
    diagnostic = diagnose_provider(codex, codex_home)
    assert (diagnostic.status, diagnostic.issues) == (
        "degraded",
        ("malformed-records", "oversized-file"),
    )

    def broken(*_args: object, **_kwargs: object) -> Iterator[bytes]:
        raise ProviderDataLimitError("provider_sqlite_file_too_large")

    monkeypatch.setattr(codex_module, "iter_bounded_jsonl_bytes", broken)
    diagnostic = diagnose_provider(codex, codex_home)
    assert (diagnostic.status, diagnostic.issues) == (
        "degraded",
        ("inspection-failed",),
    )
    assert str(tmp_path) not in json.dumps(diagnostic.to_dict())


def test_providers_json_reports_the_diagnostic_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _claude_sessions(tmp_path / "claude", 4)
    monkeypatch.setattr("cli_consumption.adapters._shared.MAX_PROVIDER_CANDIDATES", 2)
    monkeypatch.setattr(
        "cli_consumption.adapters.registry.detect_local_sources",
        lambda spec, **_: LocalSources((home,) if spec.name == "claude" else ()),
    )

    result = runner.invoke(app, ["providers", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == 3
    [claude] = [row for row in payload["providers"] if row["name"] == "claude"]
    assert (claude["status"], claude["issues"]) == ("compatible", [])
    assert str(tmp_path) not in result.output


def _three_part_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "usage.snapshot"
) -> tuple[Path, Path, Path]:
    home = _batched_claude_store(tmp_path / f"claude-{name}")
    _limit_claude_batches(monkeypatch)
    monkeypatch.setattr(snapshot_files_module, "MAX_SNAPSHOTS", 1)
    private_key, public_key, _ = _keys(tmp_path, name)
    output = tmp_path / "out" / name
    output.parent.mkdir(exist_ok=True)
    created = _snapshot_create(private_key, output, home, "--json")
    assert created.exit_code == 0, created.output
    assert json.loads(created.stdout)["files"] == 3
    return output, private_key, public_key


def _refused(public_key: Path, database: Path, *inputs: Path) -> None:
    result = _snapshot_ingest(public_key, database, *inputs)
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout) == {"error": {"code": "snapshot_file_invalid"}}
    assert not database.exists()


def test_incomplete_mixed_or_renamed_part_sets_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output, private_key, public_key = _three_part_set(tmp_path, monkeypatch)
    database = tmp_path / "copy.sqlite"
    first, second, last = (part_path(output, n) for n in (1, 2, 3))

    # A missing last part, a gap, or a repeated part is detected from the
    # signed positions even when every remaining file verifies on its own.
    _refused(public_key, database, first, second)
    _refused(public_key, database, first, last)
    _refused(public_key, database, first, second, last, last)
    hidden = tmp_path / "hidden"
    last.rename(hidden)
    _refused(public_key, database, output)
    hidden.rename(last)

    # A part of another set signed with the same key cannot replace a member.
    other_home = _batched_claude_store(tmp_path / "other")
    other = tmp_path / "other-out" / "usage.snapshot"
    other.parent.mkdir()
    assert _snapshot_create(private_key, other, other_home).exit_code == 0
    own, foreign = second.read_bytes(), part_path(other, 2).read_bytes()
    second.write_bytes(foreign)
    _refused(public_key, database, output)

    # Two complete sets whose members were swapped between their base names.
    part_path(other, 2).write_bytes(own)
    _refused(public_key, database, output, other)
    each = [part_path(base, n) for base in (output, other) for n in (1, 2, 3)]
    _refused(public_key, database, *each)
    second.write_bytes(own)
    part_path(other, 2).write_bytes(foreign)
    restored = _snapshot_ingest(public_key, tmp_path / "ok.sqlite", output, other)
    assert restored.exit_code == 0, restored.output
    one_by_one = _snapshot_ingest(public_key, tmp_path / "each.sqlite", *each)
    assert one_by_one.exit_code == 0, one_by_one.output
    alias = tmp_path / "alias"
    alias.symlink_to(output.parent, target_is_directory=True)
    aliased = [alias / first.name, second, last]
    through_alias = _snapshot_ingest(public_key, tmp_path / "alias.sqlite", *aliased)
    assert through_alias.exit_code == 0, through_alias.output

    # A member renamed to a bare part name has no base and is refused cleanly.
    shutil.copyfile(first, tmp_path / ".part-0001")
    _refused(public_key, database, tmp_path / ".part-0001", second, last)

    # Members of one set swapped between part names keep their signed position.
    second.write_bytes(last.read_bytes())
    last.write_bytes(own)
    _refused(public_key, database, output)
    last.write_bytes(second.read_bytes())
    second.write_bytes(own)

    # A standalone signed file renamed to a part name cannot join a set.
    monkeypatch.setattr(snapshot_files_module, "MAX_SNAPSHOTS", 64)
    single = tmp_path / "single.snapshot"
    assert _snapshot_create(private_key, single, other_home).exit_code == 0
    assert snapshot_input_files(single) == [single]
    shutil.copyfile(single, second)
    _refused(public_key, database, output)
    shutil.copyfile(single, tmp_path / "out" / "lonely.part-0001")
    _refused(public_key, database, tmp_path / "out" / "lonely")

    second.write_bytes(own)

    # Nor can any output be written there, as one file or as a set of parts,
    # and the member already standing there is left untouched.
    for limit in (64, 1):
        monkeypatch.setattr(snapshot_files_module, "MAX_SNAPSHOTS", limit)
        named = _snapshot_create(private_key, first, other_home, "--json")
        assert named.exit_code == 2
        assert json.loads(named.stdout) == {"error": {"code": "snapshot_file_invalid"}}
        assert snapshot_input_files(output) == [first, second, last]
        assert not part_path(first, 1).exists()
    assert _snapshot_ingest(public_key, database, output).exit_code == 0


def test_a_part_changed_after_verification_is_never_ingested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output, _, public_key = _three_part_set(tmp_path, monkeypatch)
    other, _, _ = _three_part_set(tmp_path, monkeypatch, "other.snapshot")
    files = snapshot_input_files(output)
    digests = snapshot_files_module.verify_snapshot_inputs(files, public_key)
    # Same key, valid signature, but not the bytes that were verified.
    shutil.copyfile(part_path(other, 3), files[2])
    snapshots = snapshot_files_module.iter_verified_snapshots(
        files, public_key, digests
    )
    assert next(snapshots).partial is True
    next(snapshots)
    with pytest.raises(snapshot_files_module.SnapshotFileError):
        next(snapshots)


def test_part_installation_refuses_a_non_regular_base_before_any_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _batched_claude_store(tmp_path / "claude")
    _limit_claude_batches(monkeypatch)
    monkeypatch.setattr(snapshot_files_module, "MAX_SNAPSHOTS", 1)
    private_key, _, _ = _keys(tmp_path)
    output = tmp_path / "out" / "usage.snapshot"
    output.mkdir(parents=True)

    result = _snapshot_create(private_key, output, home, "--json")

    assert result.exit_code == 2
    assert json.loads(result.stdout) == {"error": {"code": "snapshot_file_invalid"}}
    assert sorted(path.name for path in output.parent.iterdir()) == ["usage.snapshot"]


def test_an_oversized_partial_batch_is_split_across_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _claude_sessions(tmp_path / "claude", 4)
    reference = _collect_reference_forced(tmp_path, home)
    private_key, public_key, _ = _keys(tmp_path)
    output = tmp_path / "out" / "usage.snapshot"
    output.parent.mkdir()
    # One forced batch holds four sessions; a file holds about one of them.
    monkeypatch.setattr(snapshot_files_module, "MAX_PACKED_PAYLOAD_BYTES", 4_096)

    created = _snapshot_create(private_key, output, home, "--incremental", "--json")

    assert created.exit_code == 0, created.output
    payload = json.loads(created.stdout)
    # Each file-sized piece is its own signed snapshot, as ingestion counts it.
    assert payload["snapshots"] == payload["files"] > 1
    database = tmp_path / "copy.sqlite"
    ingested = _snapshot_ingest(public_key, database, output)
    assert ingested.exit_code == 0, ingested.output
    engine = create_database_engine(database)
    try:
        assert _tables(engine) == reference
    finally:
        engine.dispose()

    # A conversation above the packing bound is written alone within the
    # file's own bounds, and refused only when those bounds cannot hold it.
    monkeypatch.setattr(snapshot_files_module, "MAX_PACKED_PAYLOAD_BYTES", 256)
    alone = _snapshot_create(private_key, output, home, "--incremental", "--json")
    assert alone.exit_code == 0, alone.output
    assert json.loads(alone.stdout)["files"] == 4
    monkeypatch.setattr(snapshot_files_module, "MAX_DECOMPRESSED_BYTES", 1_024)
    refused = _snapshot_create(private_key, output, home, "--incremental", "--json")
    assert refused.exit_code == 2
    assert json.loads(refused.stdout) == {
        "error": {"code": "snapshot_payload_too_large"}
    }


def test_split_bounds_the_normalized_request_body(tmp_path: Path) -> None:
    home = _claude_sessions(tmp_path / "claude", 3)
    raw = ClaudeAdapter().collect([("desktop", home)])
    for row in raw.model_calls:
        # Optional fields that normalization adds back with their defaults.
        for name in ("cache_write_1h_input_tokens", "dedup_key"):
            row.pop(name, None)
    raw.partial = True
    bound = _tightest_bound(raw)

    parts = split_partial_snapshot(raw, bound)

    assert len(parts) > 1
    for part in parts:
        sent = Snapshot.from_dict(part.to_dict()).to_dict()
        assert len(json.dumps(sent, separators=(",", ":"))) <= bound
    with pytest.raises(SnapshotValidationError, match="snapshot_too_large"):
        split_partial_snapshot(raw, 600)


def test_split_measures_parts_with_the_request_encoder(tmp_path: Path) -> None:
    home = _claude_sessions(tmp_path / "claude", 2)
    snapshot = ClaudeAdapter().collect([("poste-" + "é" * 200, home)])
    snapshot.partial = True
    alone = split_partial_snapshot(snapshot, 1, keep_oversized=True)
    bound = max(request_size(part.to_dict()) for part in alone)
    # ASCII escaping would count every accented character six times.
    assert max(encoded_size(part.to_dict()) for part in alone) > bound

    parts = split_partial_snapshot(snapshot, bound, measure=request_size)

    assert len(parts) == 2
    assert all(request_size(part.to_dict()) <= bound for part in parts)
    with pytest.raises(SnapshotValidationError, match="snapshot_too_large"):
        split_partial_snapshot(snapshot, bound)
    with pytest.raises(SnapshotValidationError, match="snapshot_too_large"):
        split_partial_snapshot(snapshot, bound - 1, measure=request_size)


def test_sync_refuses_locally_a_conversation_above_the_request_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _claude_sessions(tmp_path / "claude", 2)
    monkeypatch.setattr(api_module, "MAX_REQUEST_BYTES", 600)
    engine = create_database_engine(tmp_path / "central.sqlite")
    try:
        with local_collector(monkeypatch, engine) as recorder:
            result = _sync("--source", f"desktop={home}", "--incremental", "--json")
        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        # Only this provider fails; the command itself is not aborted.
        assert payload["complete"] is False
        assert "error" not in payload
        [row] = payload["synchronizations"]
        assert row["error"] == {"code": "provider_limit_exceeded"}
        assert recorder.sizes == []
    finally:
        engine.dispose()


def test_claude_identity_pass_isolates_an_oversized_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _claude_sessions(tmp_path / "claude", 2)
    huge = home / "projects" / "p" / "huge.jsonl"
    huge.write_bytes(b"x" * 64 + b"\n")
    original = claude_module.iter_bounded_jsonl_bytes

    def bounded(path: Path, *args: Any, **kwargs: Any) -> Iterator[bytes]:
        if path == huge:
            raise ProviderDataLimitError("provider_line_too_large")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(claude_module, "iter_bounded_jsonl_bytes", bounded)
    batches = list(ClaudeAdapter().collect_incrementally([("desktop", home)]))

    assert sum(batch.oversized_groups for batch in batches) == 1
    assert sorted(
        row["external_id"] for batch in batches for row in batch.snapshot.conversations
    ) == ["s0", "s1"]


def test_schema_4_snapshots_keep_their_normalization_version(tmp_path: Path) -> None:
    home = _claude_sessions(tmp_path / "claude", 1)
    collected = ClaudeAdapter().collect([("desktop", home)]).to_dict()
    conversations: list[dict[str, Any]] = collected["conversations"]
    conversations[0]["normalization_version"] = 3
    payload = {**collected, "schema_version": 4, "conversations": conversations}

    upgraded = Snapshot.from_dict(payload)

    assert upgraded.schema_version == 7
    assert upgraded.partial is False
    assert upgraded.conversations[0]["normalization_version"] == 3
    with pytest.raises(SnapshotValidationError):
        Snapshot.from_dict({**payload, "schema_version": 3})
