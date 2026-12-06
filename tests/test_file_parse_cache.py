from __future__ import annotations

import json
import os
import sqlite3
import zlib
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from storage_helpers import read_table
from typer.testing import CliRunner

from cli_consumption import cli
from cli_consumption.adapters import codex
from cli_consumption.adapters._codex_zstd import zstd
from cli_consumption.commands import _collection
from cli_consumption.retention import retain_before
from cli_consumption.schema import downgrade_database, upgrade_database
from cli_consumption.storage import create_database_engine

CANARY = "PRIVATE_PAYLOAD_OR_PATH_CACHE_CANARY"


def _rollout(identifier: str, message: str = CANARY) -> bytes:
    return (
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": identifier, "cwd": "/mapped/path"},
            }
        )
        + "\n"
        + json.dumps({"type": "unrecognized", "payload": {"text": message}})
        + "\n"
    ).encode()


def _collect(database: Path | str, *args: str):
    return CliRunner().invoke(
        cli.app,
        ["collect", "--database", str(database), "--json", "--cache-stats", *args],
    )


@pytest.mark.parametrize("incremental", [False, True])
def test_local_collect_reuses_only_unchanged_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, incremental: bool
) -> None:
    home = tmp_path / CANARY
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    primary, secondary = sessions / "first.jsonl", sessions / "second.jsonl"
    primary.write_bytes(_rollout("first"))
    secondary.write_bytes(_rollout("second"))
    database = tmp_path / "cached.sqlite"
    uncached = tmp_path / "full.sqlite"
    args = [f"--source=desktop={home}"]
    if incremental:
        args.append("--incremental")
    parsed = []
    load = codex._load_rollout

    def observe(path, *args, **kwargs):
        parsed.append(path.name)
        return load(path, *args, **kwargs)

    monkeypatch.setattr(codex, "_load_rollout", observe)

    def verify(expected: list[str], *extra: str) -> None:
        parsed.clear()
        result = _collect(database, *args, *extra)
        assert result.exit_code == 0, result.output
        assert parsed == expected
        assert CANARY not in result.output

    verify(["first.jsonl", "second.jsonl"])
    verify([])
    assert _collect(uncached, *args, "--full").exit_code == 0
    engine = create_database_engine(database)
    reference = create_database_engine(uncached)
    try:
        for table in ("conversations", "turns", "model_calls", "subagents"):
            assert read_table(engine, table) == read_table(reference, table)

        added = sessions / "added.jsonl"
        added.write_bytes(_rollout("new"))
        verify(["added.jsonl"])

        original = primary.stat()
        primary.write_bytes(_rollout("first", "R" * len(CANARY)))
        os.utime(primary, ns=(original.st_atime_ns, original.st_mtime_ns))
        verify(["first.jsonl"])
        original = primary.stat()
        replacement = sessions / "replacement"
        replacement.write_bytes(primary.read_bytes())
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        replacement.replace(primary)
        verify(["first.jsonl"])

        primary.write_bytes(b"")
        verify(["first.jsonl"])
        primary.write_bytes(_rollout("first"))
        verify(["first.jsonl"])
        original = primary.stat()
        os.utime(primary, ns=(original.st_atime_ns, original.st_mtime_ns - 1_000_000))
        verify(["first.jsonl"])

        compressed = primary.with_suffix(".jsonl.zst")
        compressed.write_bytes(zstd.compress(primary.read_bytes()))
        primary.unlink()
        verify(["first.jsonl.zst"])
        verify([])
        primary.write_bytes(_rollout("first"))
        compressed.unlink()
        verify(["first.jsonl"])
        verify(["added.jsonl", "first.jsonl", "second.jsonl"], "--full")

        secondary.unlink()
        verify([])
        assert any(
            row["external_id"] == "second"
            for row in read_table(engine, "conversations")
        )
        with closing(sqlite3.connect(database)) as connection:
            dump = "".join(connection.iterdump())
            assert CANARY not in dump
            assert str(home) not in dump
            for (payload,) in connection.execute(
                "SELECT payload FROM file_parse_cache WHERE key <> 'salt'"
            ):
                assert CANARY.encode() not in zlib.decompress(payload)
                assert os.fsencode(home) not in zlib.decompress(payload)
    finally:
        reference.dispose()
        engine.dispose()


def test_content_digest_is_required_even_when_file_stamp_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    path = sessions / "source.jsonl"
    path.write_bytes(_rollout("first"))
    database = tmp_path / "cache.sqlite"
    args = [f"--source=left={tmp_path}"]
    assert _collect(database, *args).exit_code == 0

    from cli_consumption import file_parse_cache

    cached_stamp = file_parse_cache.provider_file_stamp(path)
    monkeypatch.setattr(file_parse_cache, "provider_file_stamp", lambda _: cached_stamp)
    path.write_bytes(_rollout("other"))
    result = _collect(database, *args)
    assert result.exit_code == 0, result.output
    assert "Reused 0 " in result.stderr
    engine = create_database_engine(database)
    try:
        assert {row["external_id"] for row in read_table(engine, "conversations")} == {
            "first",
            "other",
        }
    finally:
        engine.dispose()


def test_cache_namespace_tracks_source_machine_mapping_and_normalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "source.jsonl").write_bytes(_rollout("first"))
    database = tmp_path / "cache.sqlite"
    spec = _collection.resolve_adapter_spec("codex")
    assert spec is not None
    ordinary = [f"--source=left={tmp_path}"]
    copied = [f"--source=right={tmp_path}"]
    mapped = [*ordinary, "--project=special=/mapped"]

    for arguments in (ordinary, copied, mapped):
        first = _collect(database, *arguments)
        assert first.exit_code == 0, first.output
        assert "Reused 0 " in first.stderr
        second = _collect(database, *arguments)
        assert second.exit_code == 0, second.output
        assert "Reused 1 " in second.stderr

    monkeypatch.setattr(
        _collection,
        "resolve_adapter_spec",
        lambda _: replace(spec, normalization_version=spec.normalization_version + 1),
    )
    result = _collect(database, *mapped)
    assert result.exit_code == 0, result.output
    assert "Reused 0 " in result.stderr
    engine = create_database_engine(database)
    try:
        [row] = read_table(engine, "conversations")
        assert row["source_machine"] == "left"
        assert row["project"] == "special"
        assert row["normalization_version"] == spec.normalization_version + 1
    finally:
        engine.dispose()


def test_cached_malformed_records_are_still_refused_in_strict_mode(
    tmp_path: Path,
) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "source.jsonl").write_bytes(_rollout("first") + CANARY.encode() + b"\n")
    database = tmp_path / "cache.sqlite"
    args = [f"--source=left={tmp_path}", "--incremental"]
    assert _collect(database, *args).exit_code == 0
    result = _collect(database, *args, "--strict")
    assert result.exit_code == 2, result.output
    assert CANARY not in result.output


def _cache_entries(database: Path) -> int:
    with closing(sqlite3.connect(database)) as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM file_parse_cache WHERE key <> 'salt'"
        ).fetchone()[0]


def test_cache_downgrade_and_retention_remove_only_disposable_entries(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "source.jsonl").write_bytes(_rollout("first"))
    database = tmp_path / "cache.sqlite"
    args = [f"--source=left={tmp_path}"]
    assert _collect(database, *args).exit_code == 0
    engine = create_database_engine(database)
    try:
        before = read_table(engine, "conversations")
        assert _cache_entries(database) == 1
        downgrade_database(engine, "0010")
        with engine.connect() as connection:
            assert (
                connection.exec_driver_sql("SELECT id FROM conversations").scalar_one()
                == before[0]["id"]
            )
        with closing(sqlite3.connect(database)) as connection:
            assert (
                connection.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name = 'file_parse_cache'"
                ).fetchone()
                is None
            )
            connection.execute("DROP TABLE alembic_version")
        upgrade_database(engine)
        assert _cache_entries(database) == 0
        assert _collect(database, *args).exit_code == 0
        retain_before(engine, datetime(2026, 1, 1, tzinfo=UTC), apply=True)
        assert _cache_entries(database) == 0
        assert read_table(engine, "conversations") == before
    finally:
        engine.dispose()


@pytest.mark.parametrize("provider", ["amp", "continue", "pi", "claude"])
@pytest.mark.parametrize("incremental", [False, True])
def test_supported_session_files_match_full_collection(
    tmp_path: Path,
    provider: str,
    incremental: bool,
) -> None:
    from test_amp_adapter import thread
    from test_continue_adapter import session as continue_session
    from test_pi_adapter import session as pi_session

    home = tmp_path / CANARY
    if provider == "amp":
        thread(home)
    elif provider == "continue":
        continue_session(home)
    elif provider == "pi":
        pi_session(home)
    else:
        directory = home / "projects" / "test"
        directory.mkdir(parents=True)
        (directory / "conversation.jsonl").write_text(
            json.dumps({"type": "user", "sessionId": "session", "message": CANARY})
            + "\n",
            encoding="utf-8",
        )
    cache = tmp_path / "cache.sqlite"
    uncached = tmp_path / "full.sqlite"
    args = [f"--provider={provider}", f"--source=test={home}"]
    if incremental:
        args.append("--incremental")
    first = _collect(cache, *args)
    assert first.exit_code == 0, first.output
    second = _collect(cache, *args)
    assert second.exit_code == 0, second.output
    assert "Reused 1 " in second.stderr
    full = _collect(uncached, *args, "--full")
    assert full.exit_code == 0, full.output
    cached_engine = create_database_engine(cache)
    full_engine = create_database_engine(uncached)
    try:
        for table in ("conversations", "turns", "model_calls", "tool_calls"):
            assert read_table(cached_engine, table) == read_table(full_engine, table)
    finally:
        cached_engine.dispose()
        full_engine.dispose()


def test_claude_parent_is_read_when_an_agent_starts_using_it(tmp_path: Path) -> None:
    projects = tmp_path / "projects" / "project"
    agents = projects / "parent" / "subagents"
    agents.mkdir(parents=True)
    (projects / "parent.jsonl").write_text(
        '{"type":"user","sessionId":"parent","message":{"role":"user","content":"test"}}\n',
        encoding="utf-8",
    )
    args = ["--provider=claude", f"--source=test={tmp_path}"]
    database = tmp_path / "cache.sqlite"
    first = _collect(database, *args)
    assert first.exit_code == 0, first.output
    warm = _collect(database, *args)
    assert warm.exit_code == 0, warm.output
    assert "Reused 1 " in warm.stderr

    (agents / "agent-test.jsonl").write_text(
        '{"type":"user","sessionId":"parent","agentId":"test"}\n', encoding="utf-8"
    )
    changed = _collect(database, *args)
    assert changed.exit_code == 0, changed.output
    assert "Reused 0 " in changed.stderr
    reference = tmp_path / "full.sqlite"
    assert _collect(reference, *args, "--full").exit_code == 0
    cached_engine = create_database_engine(database)
    full_engine = create_database_engine(reference)
    try:
        for table in ("conversations", "turns", "model_calls", "subagents"):
            assert read_table(cached_engine, table) == read_table(full_engine, table)
    finally:
        cached_engine.dispose()
        full_engine.dispose()


def test_postgresql_cache_migration_round_trip() -> None:
    from sqlalchemy import inspect
    from storage_helpers import postgresql_engine

    with postgresql_engine() as engine:
        upgrade_database(engine)
        assert inspect(engine).has_table("file_parse_cache")
        downgrade_database(engine, "0010")
        assert not inspect(engine).has_table("file_parse_cache")
        upgrade_database(engine)
        assert inspect(engine).has_table("file_parse_cache")


@pytest.mark.parametrize("relative", ["tilde", "symlink-parent"])
def test_sqlite_url_cache_uses_the_same_literal_path_as_ingestion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relative: str,
) -> None:
    sessions = tmp_path / "source" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "source.jsonl").write_bytes(_rollout("first"))
    other_home = tmp_path / "home"
    other_engine = create_database_engine(other_home / "usage.sqlite")
    try:
        upgrade_database(other_engine)
    finally:
        other_engine.dispose()
    workspace = tmp_path / "work"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    if relative == "tilde":
        local = workspace / "~"
        local.mkdir()
        monkeypatch.setenv("HOME", str(other_home))
        target = "sqlite:///~/usage.sqlite"
    else:
        local = workspace / "branch"
        local.mkdir()
        nested = other_home / "nested"
        nested.mkdir()
        (local / "link").symlink_to(nested, target_is_directory=True)
        target = "sqlite:///branch/link/../usage.sqlite"
    args = [f"--source=left={sessions.parent}"]
    first = _collect(target, *args)
    assert first.exit_code == 0, first.output
    second = _collect(target, *args)
    assert second.exit_code == 0, second.output
    assert "Reused 1 " in second.stderr
    assert _cache_entries(local / "usage.sqlite") == 1
    assert _cache_entries(other_home / "usage.sqlite") == 0


def test_retention_rejects_pending_fragments_from_an_older_collection(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    from cli_consumption.file_parse_cache import FileCache

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    path = sessions / "source.jsonl"
    raw = _rollout("first")
    path.write_bytes(raw)
    database = tmp_path / "usage.sqlite"
    assert _collect(database, f"--source=left={tmp_path}").exit_code == 0
    assert _cache_entries(database) == 1

    from hashlib import sha256

    records = codex.CodexAdapter().collect([("left", tmp_path)])
    engine = create_database_engine(database)
    try:
        with FileCache(database).open() as cache:
            probe = cache.probe("codex", 1, "left", path, [])
            cache.remember(
                probe,
                path,
                sha256(raw).hexdigest(),
                len(raw),
                records,
                read_malformed=0,
            )
            retain_before(engine, datetime(2026, 1, 1, tzinfo=UTC), apply=True)
            cache.publish()
        assert _cache_entries(database) == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("corruption", ["relationship", "timestamp"])
def test_invalid_cached_fragment_causes_a_reparse(
    tmp_path: Path, corruption: str
) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "source.jsonl").write_bytes(_rollout("first"))
    database = tmp_path / "usage.sqlite"
    args = [f"--source=left={tmp_path}"]
    assert _collect(database, *args).exit_code == 0
    with closing(sqlite3.connect(database)) as connection, connection:
        (packed,) = connection.execute(
            "SELECT payload FROM file_parse_cache WHERE key <> 'salt'"
        ).fetchone()
        document = json.loads(zlib.decompress(packed))
        if corruption == "timestamp":
            document["snapshot"]["conversations"][0]["started_at"] = (
                "0001-01-01T00:00:00+01:00"
            )
        else:
            document["snapshot"]["tool_calls"].append(
                {
                    "id": "synthetic-tool",
                    "conversation_id": "unrelated-conversation",
                    "sequence": 1,
                    "turn_id": None,
                    "timestamp": None,
                    "tool_name": "read",
                    "outer_tool_name": "read",
                }
            )
        connection.execute(
            "UPDATE file_parse_cache SET payload = ? WHERE key <> 'salt'",
            (zlib.compress(json.dumps(document).encode()),),
        )
    result = _collect(database, *args)
    assert result.exit_code == 0, result.output
    assert "Reused 0 " in result.stderr
    result = _collect(database, *args)
    assert result.exit_code == 0, result.output
    assert "Reused 1 " in result.stderr


def test_fragment_encoding_refuses_entries_past_both_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cli_consumption import file_parse_cache
    from cli_consumption.models import Snapshot

    fragment = Snapshot(provider="codex")
    assert file_parse_cache._encode_fragment(fragment, 0) is not None
    with monkeypatch.context() as limits:
        limits.setattr(file_parse_cache, "_MAX_FRAGMENT_BYTES", 10)
        assert file_parse_cache._encode_fragment(fragment, 0) is None
    monkeypatch.setattr(file_parse_cache, "_MAX_ENTRY_BYTES", 10)
    assert file_parse_cache._encode_fragment(fragment, 0) is None


@pytest.mark.parametrize("compressed", [False, True])
def test_warm_collection_splits_read_budget_without_reparsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compressed: bool
) -> None:
    from cli_consumption.adapters import _shared

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    raw_first, raw_second = _rollout("first"), _rollout("other")
    stored_first, stored_second = raw_first, raw_second
    if compressed:
        stored_first, stored_second = (
            zstd.compress(raw_first),
            zstd.compress(raw_second),
        )
    suffix = ".jsonl.zst" if compressed else ".jsonl"
    (sessions / f"first{suffix}").write_bytes(stored_first)
    (sessions / f"other{suffix}").write_bytes(stored_second)
    budget = len(stored_first) + len(stored_second) - 1
    if compressed:
        budget += len(raw_first) + len(raw_second)
    monkeypatch.setattr(_shared, "MAX_PROVIDER_READ_BYTES", budget)
    database = tmp_path / "usage.sqlite"
    args = [f"--source=left={tmp_path}", "--incremental"]
    cold = _collect(database, *args)
    assert cold.exit_code == 0, cold.output

    def unexpected_parse(*_args, **_kwargs):
        pytest.fail("the read budget split should reuse both cached fragments")

    monkeypatch.setattr(codex, "_load_rollout", unexpected_parse)
    warm = _collect(database, *args)
    assert warm.exit_code == 0, warm.output
    assert "Reused 2 " in warm.stderr
    assert json.loads(warm.stdout)["ingestions"][0]["batches"] == 2
