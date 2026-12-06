from __future__ import annotations

import builtins
import io
import json
import ntpath
import os
import posixpath
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from storage_helpers import read_table

from cli_consumption.adapters import antigravity
from cli_consumption.adapters.antigravity import AntigravityAdapter
from cli_consumption.adapters.base import UnsupportedProviderFormat
from cli_consumption.adapters.registry import (
    detect_local_sources,
    diagnose_provider,
    resolve_adapter_spec,
)
from cli_consumption.api import create_app
from cli_consumption.dashboard import generate_dashboard
from cli_consumption.exporting import export_csv
from cli_consumption.models import MAX_MODELS_PER_CONVERSATION, Snapshot
from cli_consumption.storage import (
    TABLES,
    create_database_engine,
    ingest_snapshot,
)

CANARY = b"private text alice@example.test"
CONVERSATION = "01234567-89ab-4cde-8f01-23456789abcd"
T3_PROFILE = "a" * 64


def _varint(value: int) -> bytes:
    buffer = bytearray()
    while value > 127:
        buffer.append((value & 127) | 128)
        value >>= 7
    buffer.append(value)
    return bytes(buffer)


def _pb(**fields: int | bytes) -> bytes:
    payload = bytearray()
    for key, value in fields.items():
        number = int(key.removeprefix("f"))
        if isinstance(value, bytes):
            payload.extend(_varint((number << 3) | 2) + _varint(len(value)) + value)
        else:
            payload.extend(_varint(number << 3) + _varint(value))
    return bytes(payload)


def _time(offset: int) -> bytes:
    return _pb(f1=1_780_000_000 + offset, f2=500_000_000)


def _step(
    index: int, step_type: int, *, status: int = 3, name: bytes | None = None
) -> tuple[int, int, int, int, bytes, bytes]:
    fields = _pb(f1=_time(index), f32=_time(index), f8=_time(index + 1), f35=CANARY)
    if name:
        fields += _pb(f4=_pb(f1=CANARY, f2=name, f3=CANARY))
    return index, step_type, status, 0, fields, CANARY


def _call(
    step: int, model: bytes = b"gemini-example", *, usage: bytes | None = None
) -> bytes:
    if usage is None:
        usage = _pb(f2=10, f3=8, f4=4, f5=20, f9=3, f10=5, f11=CANARY)
    chat = _pb(f1=CANARY, f2=CANARY, f4=usage, f8=CANARY, f19=model)
    return _pb(f1=chat, f2=_varint(step), f9=CANARY)


def _database(home: Path, *, partial: bool = False) -> Path:
    path = home / "conversations" / f"{CONVERSATION}.db"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE trajectory_meta (cascade_id TEXT, trajectory_type INTEGER);
            CREATE TABLE steps (
                idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER,
                step_format INTEGER, metadata BLOB, step_payload BLOB
            );
            CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB);
            CREATE TABLE parent_references (idx INTEGER PRIMARY KEY, data BLOB);
        """)
        db.execute("INSERT INTO trajectory_meta VALUES (?, 4)", (CONVERSATION,))
        db.executemany(
            "INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?)",
            [
                _step(0, 14),
                _step(1, 15),
            ],
        )
        db.execute("INSERT INTO gen_metadata VALUES (0, ?)", (_call(1),))
        if not partial:
            db.executemany(
                "INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?)",
                [
                    _step(2, 132, status=7, name=b"read_file"),
                    _step(3, 132, name=b"list_directory"),
                    _step(4, 15),
                    _step(5, 14),
                    _step(6, 15, status=2),
                    _step(7, 132, status=2, name=b"write_file"),
                ],
            )
            db.executemany(
                "INSERT INTO gen_metadata VALUES (?, ?)",
                [
                    (1, _call(4, b"gemini-other")),
                    (2, _call(6, usage=_pb(f2=1))),
                    (3, _pb(f7=b"", f2=7)),  # Injected action.
                ],
            )
    return path


def test_multiple_roots_pick_complete_copy_and_normalize_metadata(
    tmp_path: Path,
) -> None:
    t3 = tmp_path / "profiles"
    _database(t3 / T3_PROFILE / "antigravity-acp", partial=True)
    standalone = tmp_path / "standalone"
    _database(standalone)
    sources = [("a", t3), ("b", standalone)]
    snapshot = AntigravityAdapter().collect(sources)
    assert (
        AntigravityAdapter().collect(list(reversed(sources))).to_dict()
        == snapshot.to_dict()
    )
    assert Snapshot.from_dict(snapshot.to_dict())
    (conversation,) = snapshot.conversations
    assert conversation["id"] == f"antigravity:{CONVERSATION}"
    assert conversation["source_machine"] == "b"
    assert conversation["duration_seconds"] == 8
    assert conversation["models"] == ["gemini-example", "gemini-other"]
    assert conversation["total_tokens"] == 85
    assert snapshot.duplicate_conversations == 1
    assert snapshot.malformed_records == 0
    first, second = snapshot.turns
    assert (first["status"], first["duration_ms"], first["total_tokens"]) == (
        "completed",
        5_000,
        84,
    )
    assert second["status"] == "in-progress"
    assert second["ended_at"] is None
    assert [call["turn_id"] for call in snapshot.model_calls] == [
        first["id"],
        first["id"],
        second["id"],
    ]
    call = snapshot.model_calls[0]
    assert call["timestamp"] is not None
    assert (
        call["input_tokens"],
        call["uncached_input_tokens"],
        call["cached_input_tokens"],
        call["cache_write_input_tokens"],
        call["visible_output_tokens"],
        call["reasoning_output_tokens"],
    ) == (34, 10, 20, 4, 5, 3)
    assert [(tool["tool_name"], tool["outcome"]) for tool in snapshot.tool_calls] == [
        ("read_file", "failed"),
        ("list_directory", "completed"),
        ("write_file", "unknown"),
    ]
    assert CANARY.decode() not in json.dumps(snapshot.to_dict())


def test_malformed_records_are_isolated_and_forks_skipped(tmp_path: Path) -> None:
    root = tmp_path / "store"
    path = _database(root)
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            "INSERT INTO gen_metadata VALUES (?, ?)",
            [
                (10, _pb(f1=b"") + b"\x80" + CANARY),
                (11, _call(4, usage=_pb(f3=2, f9=3))),
                (12, _call(4)),
                (13, _call(4, usage=_pb(f2=2**64 - 1))),
                (14, _call(999)),
            ],
        )
        db.execute(
            "INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?)", _step(8, 132, name=CANARY)
        )
    snapshot = AntigravityAdapter().collect([("dev", root)])
    assert snapshot.malformed_records == 6
    assert len(snapshot.model_calls) == len(snapshot.tool_calls) == 3
    assert CANARY.decode() not in json.dumps(snapshot.to_dict())

    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO parent_references VALUES (0, ?)", (CANARY,))
    assert not AntigravityAdapter().collect([("dev", root)]).conversations


def test_duplicate_planner_links_are_ordered_after_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "store"
    path = _database(home)
    adapter = AntigravityAdapter()
    expected = adapter.collect([("machine", home)]).to_dict()
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE INDEX generation_cover ON gen_metadata (data, idx);
            CREATE INDEX steps_cover ON steps
                (metadata, idx, step_type, status, step_format);
        """)
        db.execute(
            "INSERT INTO gen_metadata VALUES (10, ?)", (_call(1, b"extra-model"),)
        )

    open_sqlite = antigravity.open_provider_sqlite
    queries: list[str] = []

    @contextmanager
    def reverse_rows(path, budget):
        with open_sqlite(path, budget) as db:
            db.execute("PRAGMA reverse_unordered_selects=ON")
            db.set_trace_callback(queries.append)
            yield db

    monkeypatch.setattr(antigravity, "open_provider_sqlite", reverse_rows)
    expected["malformed_records"] += 1
    assert adapter.collect([("machine", home)]).to_dict() == expected
    reads = [query.replace('"', "") for query in queries if query.startswith("SELECT ")]
    assert any("FROM gen_metadata NOT INDEXED" in query for query in reads)
    assert any("FROM steps NOT INDEXED" in query for query in reads)
    assert all("NOT INDEXED" in query for query in reads)


def test_schema_without_unique_step_indices_is_rejected(tmp_path: Path) -> None:
    path = _database(tmp_path)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            ALTER TABLE steps RENAME TO old_steps;
            CREATE TABLE steps AS SELECT * FROM old_steps;
            INSERT INTO steps SELECT * FROM old_steps WHERE idx = 1;
            DROP TABLE old_steps;
        """)
    with pytest.raises(
        UnsupportedProviderFormat, match="unsupported_antigravity_schema"
    ):
        AntigravityAdapter().collect([("dev", tmp_path)])


def test_non_rowid_primary_key_is_rejected(tmp_path: Path) -> None:
    path = _database(tmp_path)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            ALTER TABLE gen_metadata RENAME TO old_generation;
            CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY DESC, data BLOB);
            INSERT INTO gen_metadata SELECT * FROM old_generation;
            DROP TABLE old_generation;
        """)
    with pytest.raises(
        UnsupportedProviderFormat, match="unsupported_antigravity_schema"
    ):
        AntigravityAdapter().collect([("dev", tmp_path)])


def test_user_table_cannot_shadow_direct_schema_pragmas(tmp_path: Path) -> None:
    path = _database(tmp_path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE pragma_table_info (ignored INTEGER)")
    snapshot = AntigravityAdapter().collect([("dev", tmp_path)])
    assert len(snapshot.conversations) == 1
    assert snapshot.malformed_records == 0


def _tool_outcome_copies(tmp_path: Path) -> tuple[Snapshot, Snapshot]:
    first, second = tmp_path / "first", tmp_path / "second"
    path = _database(first)
    _database(second)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE steps SET status = 2 WHERE idx = 3")
    adapter = AntigravityAdapter()
    incomplete = adapter.collect([("machine", first)])
    complete = adapter.collect([("machine", second)])
    return incomplete, complete


def test_duplicate_copy_prefers_terminal_tool_evidence(tmp_path: Path) -> None:
    _, complete = _tool_outcome_copies(tmp_path)
    adapter = AntigravityAdapter()
    merged = adapter.collect(
        [("machine", tmp_path / "first"), ("machine", tmp_path / "second")]
    )
    assert merged.tool_calls == complete.tool_calls
    assert merged.duplicate_conversations == 1


def test_model_summary_limit_preserves_individual_calls(tmp_path: Path) -> None:
    home = tmp_path / "store"
    path = _database(home, partial=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            "INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?)",
            (
                _step(index + 1, 15)
                for index in range(1, MAX_MODELS_PER_CONVERSATION + 1)
            ),
        )
        db.executemany(
            "INSERT INTO gen_metadata VALUES (?, ?)",
            (
                (index, _call(index + 1, f"gemini-synthetic-{index:03}".encode()))
                for index in range(1, MAX_MODELS_PER_CONVERSATION + 1)
            ),
        )
    snapshot = AntigravityAdapter().collect([("machine", home)])
    assert Snapshot.from_dict(snapshot.to_dict())
    assert len(snapshot.conversations[0]["models"]) == MAX_MODELS_PER_CONVERSATION
    assert len(snapshot.model_calls) == MAX_MODELS_PER_CONVERSATION + 1


def test_discovery_only_opens_uuid_databases_and_ignores_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("ANTIGRAVITY_HOME", raising=False)
    t3 = tmp_path / ".t3/userdata/providers/antigravity"
    profile = t3 / T3_PROFILE / "antigravity-acp"
    db = _database(profile)
    (t3 / "brain").mkdir()
    standalone = tmp_path / ".gemini" / "antigravity-cli"
    db2 = _database(standalone)
    (standalone / "brain" / "antigravity-acp").mkdir(parents=True)
    forbidden = (
        "antigravity-oauth-token",
        "installation_id",
        "settings.json",
        "mcp_config.json",
        "conversation_summaries.db",
        "brain/transcript.db",
        f"brain/antigravity-acp/conversations/{CONVERSATION}.db",
        "conversations/other.db",
    )
    for name in forbidden:
        path = profile / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(CANARY)
    link = db.parent / "00000000-0000-0000-0000-000000000001.db"
    link.symlink_to(profile / "antigravity-oauth-token")

    opened = []
    real_open = sqlite3.connect

    def track_open(database: str, **kwargs):
        opened.append(database.split("?")[0])
        return real_open(database, **kwargs)

    monkeypatch.setattr(antigravity.sqlite3, "connect", track_open)
    os_open = Mock(wraps=os.open)
    builtin_open = Mock(wraps=builtins.open)
    io_open = Mock(wraps=io.open)  # Also covers Path.open and Path.read_*.
    monkeypatch.setattr(os, "open", os_open)
    monkeypatch.setattr(builtins, "open", builtin_open)
    monkeypatch.setattr(io, "open", io_open)
    spec = resolve_adapter_spec("antigravity")
    assert spec is not None

    events: list[tuple[str, Path]] | None = []

    def observe_file_access(event: str, args: tuple[object, ...]) -> None:
        if events is not None and event in {"open", "os.scandir", "os.listdir"}:
            target = args[0]
            assert target is None or isinstance(target, (str, bytes, os.PathLike))
            events.append((event, Path(os.fsdecode(target or ".")).absolute()))

    sys.addaudithook(observe_file_access)
    try:
        assert detect_local_sources(spec).paths == (t3, standalone)
        assert diagnose_provider(spec).status == "degraded"  # Rejected link.
        assert opened == [db.as_uri(), db2.as_uri()]
        monkeypatch.setenv("ANTIGRAVITY_HOME", str(profile))
        assert detect_local_sources(spec).paths == (profile,)
        assert diagnose_provider(spec).issues == ("malformed-records",)
        assert opened == [db.as_uri(), db2.as_uri(), db.as_uri()]
    finally:
        observed = events
        events = None

    # Assert the allowlist across both discovery paths, including the rejected link.
    assert [entry.args[0] for entry in os_open.call_args_list] == [db, db2, db]
    builtin_open.assert_not_called()
    io_open.assert_not_called()
    assert [path for event, path in observed if event == "open"] == [db, db2, db]
    enumerated = {path.resolve() for event, path in observed if event != "open"}
    t3 = t3.resolve()
    assert {path for path in enumerated if path.is_relative_to(t3)} <= {
        t3,
        t3 / "conversations",
        profile.resolve(),
        db.parent.resolve(),
    }
    for home, database in ((profile, db), (standalone, db2)):
        conversations = database.parent.resolve()
        home = home.resolve()
        assert conversations in enumerated
        assert all(
            not path.is_relative_to(home) or path in {home, conversations}
            for path in enumerated
        )


@pytest.mark.parametrize("windows", [False, True])
def test_discovery_matches_database_suffix_using_platform_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    directory = tmp_path / "conversations"
    directory.mkdir()
    database = directory / f"{CONVERSATION}.DB"
    database.touch()
    (directory / "not-a-uuid.DB").touch()
    monkeypatch.setattr(
        os.path, "normcase", ntpath.normcase if windows else posixpath.normcase
    )

    assert list(antigravity._databases(tmp_path)) == ([database] if windows else [])


@pytest.mark.parametrize("empty_conversations", [False, True])
def test_override_t3_root_can_share_the_name_of_a_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty_conversations: bool
) -> None:
    root = tmp_path / "antigravity-acp"
    _database(root / T3_PROFILE / "antigravity-acp")
    if empty_conversations:
        (root / "conversations").mkdir()
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(root))
    spec = resolve_adapter_spec("antigravity")
    assert spec is not None
    sources = detect_local_sources(spec)
    assert sources.paths == (root,)
    snapshot = AntigravityAdapter().collect([("dev", root)])
    assert len(snapshot.conversations) == 1


def test_incomplete_wal_skips_only_the_unreadable_database(tmp_path: Path) -> None:
    home = tmp_path / "store"
    good = _database(home)
    source = tmp_path / "source.db"
    orphan = good.parent / "00000000-0000-0000-0000-000000000001.db"
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE records (payload TEXT)")
        writer.commit()
        orphan.write_bytes(source.read_bytes())
        Path(f"{orphan}-wal").write_bytes(Path(f"{source}-wal").read_bytes())

    snapshot = AntigravityAdapter().collect([("dev", home)])
    assert snapshot.malformed_records == 1
    assert len(snapshot.conversations) == 1
    assert snapshot.conversations[0]["id"] == f"antigravity:{good.stem}"
    assert not Path(f"{orphan}-shm").exists()


def test_ingestion_exports_and_reporting_keep_only_usage(
    tmp_path: Path, caplog
) -> None:
    home = tmp_path / "standalone"
    _database(home)
    sources = [("dev", home)]
    snapshot = AntigravityAdapter().collect(sources)
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        assert ingest_snapshot(engine, snapshot).written == 1
        assert (
            ingest_snapshot(engine, AntigravityAdapter().collect(sources)).skipped == 1
        )
        stored = {name: read_table(engine, name) for name in TABLES}
        assert CANARY.decode() not in json.dumps(stored, default=str)
        for file in export_csv(engine, tmp_path / "exports"):
            assert CANARY not in file.read_bytes()
        dashboard = tmp_path / "report.html"
        generate_dashboard(engine, dashboard)
        assert CANARY not in dashboard.read_bytes()
        reader, writer = "test-reader", "test-writer"
        with TestClient(
            create_app(engine, api_token=writer, read_token=reader)
        ) as client:
            route = "/api/v1/reporting/tool-outcomes"
            payload = {
                "version": 1,
                "profile": "detailed",
                "window": {"since": None, "until": None},
                "filters": {},
            }
            assert client.post(route, json=payload).status_code == 401
            response = client.post(
                route, json=payload, headers={"Authorization": f"Bearer {reader}"}
            )
            assert response.status_code == 200
            assert CANARY not in response.content
            assert response.json()["tool_outcomes"]["coverage"] == [
                {
                    "source": "sqlite-step-status",
                    "completed": 1,
                    "failed": 1,
                    "unknown": 1,
                }
            ]
        assert CANARY.decode() not in caplog.text
    finally:
        engine.dispose()
