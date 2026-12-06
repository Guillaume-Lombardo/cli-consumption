from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from itertools import permutations
from pathlib import Path

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from storage_helpers import postgresql_engine, read_table
from test_claude_replicated_calls import _home as claude_home
from test_qwen_adapter import CANARY, session
from typer.testing import CliRunner

from cli_consumption import cli
from cli_consumption.adapters.claude import ClaudeAdapter
from cli_consumption.adapters.qwen import QwenAdapter
from cli_consumption.commands import _collection
from cli_consumption.models import Snapshot, SnapshotValidationError
from cli_consumption.retention import retain_before
from cli_consumption.schema import downgrade_database, verify_current_database_schema
from cli_consumption.snapshot_extraction import extract_snapshots
from cli_consumption.storage import create_database_engine, ingest_snapshot
from cli_consumption.usage_report import UsageQuery, aggregate_usage


@contextmanager
def _database(tmp_path: Path, backend: str):
    if backend == "postgresql":
        with postgresql_engine() as engine:
            yield engine
    else:
        engine = create_database_engine(tmp_path / "usage.sqlite")
        try:
            yield engine
        finally:
            engine.dispose()


@contextmanager
def _statement_verbs(engine: Engine):
    verbs: list[str] = []

    def capture_verb(_conn, _cursor, statement, _parameters, _context, _many):
        verbs.append(statement.split()[0].upper())

    event.listen(engine, "before_cursor_execute", capture_verb)
    try:
        yield verbs
    finally:
        event.remove(engine, "before_cursor_execute", capture_verb)


def _qwen_versions(home: Path) -> tuple[Snapshot, Snapshot]:
    latest = QwenAdapter().collect([("local", home)])
    legacy = Snapshot.from_dict(latest.to_dict())
    for collection in (legacy.conversations, legacy.turns, legacy.model_calls):
        for row in collection:
            if row["input_tokens"] >= 100:
                # The OpenAI-compatible route used to count 5 reasoning tokens twice.
                for field in ("visible_output_tokens", "output_tokens", "total_tokens"):
                    row[field] += 5
    latest.conversations[0]["normalization_version"] = 1
    return legacy, latest


@pytest.mark.parametrize("backend", ("sqlite", "postgresql"))
@pytest.mark.parametrize("provider", ("qwen", "claude"))
def test_upgrade_from_0009_replaces_normalized_history_and_keeps_stable_ids(
    tmp_path: Path, backend: str, provider: str
) -> None:
    if provider == "qwen":
        home = tmp_path / "qwen"
        session(home)
        legacy, current = _qwen_versions(home)
    else:
        home = claude_home(tmp_path, ("original", "forked"))
        current = ClaudeAdapter().collect([("local", home)])
        legacy = Snapshot.from_dict(current.to_dict())
        for call in legacy.model_calls:
            call["dedup_key"] = None
        for record in current.conversations:
            record["normalization_version"] = 1

    with _database(tmp_path, backend) as engine:
        ingest_snapshot(engine, legacy)
        downgrade_database(engine, "0009")
        # Simulate the published unversioned layout as well as an explicit revision.
        if provider == "qwen":
            with engine.begin() as connection:
                connection.execute(text("DROP TABLE alembic_version"))

        def report_tokens() -> int:
            tokens = aggregate_usage(engine, UsageQuery()).totals.tokens
            assert tokens is not None
            return tokens.total

        before = report_tokens()
        assert ingest_snapshot(engine, current, record_unchanged=False).written == len(
            current.conversations
        )
        assert report_tokens() < before
        with engine.connect() as connection:
            verify_current_database_schema(connection)
        for table in ("conversations", "turns", "model_calls"):
            stored = read_table(engine, table)
            records = getattr(current, table)
            assert {row["id"]: row["total_tokens"] for row in stored} == {
                row["id"]: row["total_tokens"] for row in records
            }
            assert CANARY not in json.dumps(stored)
        runs = read_table(engine, "ingestion_runs")
        with engine.connect() as connection:
            scopes = connection.execute(text("SELECT * FROM subagent_scopes")).all()
        with _statement_verbs(engine) as verbs:
            replay = ingest_snapshot(engine, current, record_unchanged=False)
        assert not {"INSERT", "UPDATE", "DELETE"}.intersection(verbs)
        assert replay.written == 0
        assert replay.run_id is None
        assert read_table(engine, "ingestion_runs") == runs
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT * FROM subagent_scopes")).all()
                == scopes
            )

        downgrade_database(engine, "0009")
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT COUNT(*) FROM turns")) == len(
                current.turns
            )
            assert connection.scalar(text("SELECT COUNT(*) FROM model_calls")) == len(
                current.model_calls
            )


@pytest.mark.parametrize("backend", ("sqlite", "postgresql"))
def test_fresh_incremental_then_regular_replay_does_not_mutate_empty_graph(
    tmp_path: Path, backend: str
) -> None:
    home = tmp_path / "source"
    session(home)
    _, current = _qwen_versions(home)
    with _database(tmp_path, backend) as engine:
        first = ingest_snapshot(
            engine,
            current,
            authoritative_subagent_scopes=frozenset(),
            record_unchanged=False,
        )
        assert first.written == 1
        with _statement_verbs(engine) as verbs:
            replay = ingest_snapshot(engine, current, record_unchanged=False)
        assert replay.run_id is None
        assert not {"INSERT", "UPDATE", "DELETE"}.intersection(verbs)
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT COUNT(*) FROM subagent_scopes")) == 0


def test_postgresql_retention_can_delete_edges_before_ingestion_replaces_them() -> None:
    graph = Snapshot(
        provider="codex",
        subagents=[
            {
                "id": "codex:local:child",
                "provider": "codex",
                "source_machine": "local",
                "parent_thread_id": "parent",
                "child_thread_id": "child",
                "status": "completed",
                "created_at_ms": 1,
                "updated_at_ms": 2,
                "agent_role": "worker",
                "tokens_used": 3,
            }
        ],
    )
    with postgresql_engine() as engine:
        ingest_snapshot(engine, graph)
        before = read_table(engine, "ingestion_runs")
        retained = False

        def run_retention(_conn, _cursor, statement, _parameters, _context, _many):
            nonlocal retained
            if not retained and statement.startswith("DELETE FROM subagents"):
                retained = True
                result = retain_before(
                    engine, datetime(2026, 1, 1, tzinfo=UTC), apply=True
                )
                assert result.subagents == 1

        event.listen(engine, "before_cursor_execute", run_retention)
        try:
            replay = ingest_snapshot(
                engine,
                Snapshot(provider="codex"),
                authoritative_subagent_scopes=frozenset({("codex", "local")}),
                record_unchanged=False,
            )
        finally:
            event.remove(engine, "before_cursor_execute", run_retention)
        assert retained
        assert replay.run_id is None
        assert read_table(engine, "ingestion_runs") == before
        assert not read_table(engine, "subagents")


def test_order_independent_selection_uses_version_only_for_equal_event_counts(
    tmp_path: Path,
) -> None:
    home = tmp_path / "source"
    session(home)
    old, current = _qwen_versions(home)
    truncated = Snapshot.from_dict(current.to_dict())
    truncated.conversations[0]["event_count"] -= 1
    truncated.conversations[0]["normalization_version"] = 2

    for index, copies in enumerate(permutations((old, current, truncated))):
        engine = create_database_engine(tmp_path / f"order-{index}.sqlite")
        try:
            for copy in copies:
                ingest_snapshot(engine, copy)
            [stored] = read_table(engine, "conversations")
            assert stored["normalization_version"] == 1
            assert stored["total_tokens"] == current.conversations[0]["total_tokens"]
        finally:
            engine.dispose()


@pytest.mark.parametrize("incremental", (False, True))
def test_cli_recollects_unchanged_source_and_preserves_history_if_it_disappears(
    tmp_path: Path, incremental: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    home = tmp_path / "qwen"
    path = session(home)
    old, _ = _qwen_versions(home)
    database = tmp_path / "usage.sqlite"
    engine = create_database_engine(database)
    try:
        ingest_snapshot(engine, old)
        runner = CliRunner()
        args = [
            "collect",
            "--provider",
            "qwen",
            "--source",
            f"local={home}",
            "--database",
            str(database),
            "--json",
        ]
        if incremental:
            args.append("--incremental")

        def collect_written(arguments: list[str] = args) -> int:
            result = runner.invoke(cli.app, arguments)
            assert result.exit_code == 0, result.output
            return json.loads(result.output)["ingestions"][0]["written"]

        assert collect_written() == 1
        spec = _collection.resolve_adapter_spec("qwen")
        assert spec is not None
        next_spec = replace(spec, normalization_version=2)
        monkeypatch.setattr(_collection, "resolve_adapter_spec", lambda _: next_spec)
        assert collect_written() == 1
        assert (
            extract_snapshots(database)[0].conversations[0]["normalization_version"]
            == 2
        )
        before = read_table(engine, "ingestion_runs")
        assert collect_written() == 0
        alternate = args[:-1] if incremental else [*args, "--incremental"]
        assert collect_written(alternate) == 0
        assert read_table(engine, "ingestion_runs") == before

        path.unlink()
        [stored] = read_table(engine, "conversations")
        assert collect_written() == 0
        assert read_table(engine, "conversations") == [stored]
        assert read_table(engine, "ingestion_runs") == before
    finally:
        engine.dispose()


@pytest.mark.parametrize("invalid", (True, 0, -1, 2**31, 1.0, CANARY))
def test_snapshot_rejects_invalid_normalization_versions(
    tmp_path: Path, invalid: object
) -> None:
    session(tmp_path)
    _, current = _qwen_versions(tmp_path)
    payload = current.to_dict()
    payload["conversations"][0]["normalization_version"] = invalid
    with pytest.raises(SnapshotValidationError, match=r"^invalid_snapshot$"):
        Snapshot.from_dict(payload)


def test_schema_3_must_omit_normalization_version(tmp_path: Path) -> None:
    session(tmp_path)
    _, current = _qwen_versions(tmp_path)
    payload = current.to_dict()
    payload["schema_version"] = 3
    with pytest.raises(SnapshotValidationError, match=r"^invalid_snapshot$"):
        Snapshot.from_dict(payload)
    payload["conversations"][0].pop("normalization_version")
    assert Snapshot.from_dict(payload).conversations[0]["normalization_version"] is None
