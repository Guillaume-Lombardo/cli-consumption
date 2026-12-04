from __future__ import annotations

import io
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert, inspect, select, text
from storage_helpers import postgresql_engine
from test_snapshot_extraction import _snapshot
from test_statusline import _command, _environment, _stdin
from typer.testing import CliRunner

from cli_consumption import statusline, statusline_quota
from cli_consumption.block_report import aggregate_blocks, render_blocks
from cli_consumption.cli import app
from cli_consumption.reporting import ReportFilters
from cli_consumption.retention import retain_before
from cli_consumption.schema import downgrade_database, verify_current_database_schema
from cli_consumption.snapshot_extraction import extract_snapshots
from cli_consumption.statusline_quota import QUOTA_TABLE, RETENTION
from cli_consumption.storage import (
    GitCommit,
    StatuslineQuotaObservation,
    create_database_engine,
    ingest_snapshot,
    initialize_database,
)
from cli_consumption.timestamps import canonical_timestamp

CANARY = "QUOTA-SECRET-CANARY"
OPTIONS = ["--format", "quota", "--no-color", "--timezone", "UTC"]
TABLE = StatuslineQuotaObservation.__table__


def _window(now: datetime, percent: float = 42.125, hours: int = 1) -> dict[str, Any]:
    return {
        "used_percentage": percent,
        "resets_at": (now + timedelta(hours=hours)).timestamp(),
    }


def _output(path: Path, now: datetime, data: bytes, *, record: bool = True) -> str:
    output = io.StringIO()
    arguments = [*OPTIONS, "--database", str(path)]
    if record:
        arguments.append("--record-quotas")
    assert (
        statusline.main(
            arguments, now=now, stdin=io.BytesIO(data), stdout=output, environ={}
        )
        == 0
    )
    return output.getvalue()


def _rows(path: Path) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(
            f"SELECT * FROM {QUOTA_TABLE} ORDER BY minute, window"  # noqa: S608
        ).fetchall()


def test_opt_in_records_only_allowed_fields_and_never_transfers_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, capsys
) -> None:
    path = tmp_path / "quota.sqlite"
    now = datetime.now(UTC)
    engine = create_database_engine(path)
    codex = _snapshot("codex", "synthetic")
    codex.rate_limit_samples.append(
        {
            "conversation_id": "codex:synthetic",
            "sequence": 1,
            "window": "primary",
            "window_minutes": 300,
            "timestamp": canonical_timestamp(now - timedelta(minutes=5)),
            "resets_at": canonical_timestamp(now + timedelta(hours=2)),
            "used_percent": 60.0,
            "rate_limit_reached_type": None,
            "spend_control_reached": None,
        }
    )
    git_commit = {
        "project": "synthetic",
        "fingerprint": "a" * 32,
        "committed_at": canonical_timestamp(
            now.replace(minute=0, second=0, microsecond=0)
        ),
        "additions": 1,
        "deletions": 0,
        "files_changed": 1,
        "author_identity": None,
    }
    codex.partial = True
    codex.git_commits.append(git_commit)
    ingest_snapshot(engine, codex)
    original = [item.to_dict() for item in extract_snapshots(path)]
    data = _stdin(
        session=CANARY,
        transcript=f"/private/{CANARY}.jsonl",
        rate_limits={
            "five_hour": _window(now),
            "seven_day": _window(now, 17.25, 144),
            "spend_limit": {
                **_window(now, 105.5, 720),
                "used_usd": 987654.321,
                "limit_usd": 888888.888,
                "period": CANARY,
            },
            CANARY: _window(now, 88),
        },
    )
    statements: list[str] = []
    connect = sqlite3.connect

    def trace_writes(database, *args, **kwargs):
        connection = connect(database, *args, **kwargs)
        if str(database).endswith("mode=rw"):
            connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", trace_writes)
    before = path.read_bytes()
    default = _output(path, now, data, record=False)
    assert "5h 42%" in default and "spend" not in default
    assert path.read_bytes() == before
    assert not _rows(path)
    recorded = _output(path, now, data)
    assert "spend 106%" in recorded
    assert [(row[1], row[3]) for row in _rows(path)] == [
        ("5h", 42.125),
        ("7d", 17.25),
        ("spend", 105.5),
    ]

    report = aggregate_blocks(engine, ReportFilters(), as_of=now)
    assert [item["provider"] for item in report["blocks"]] == [
        "codex",
        "claude",
        "claude",
        "claude",
    ]
    claude_blocks = report["blocks"][1:]
    assert [(item["window"], item["used_percent"]) for item in claude_blocks] == [
        ("5h", 42.125),
        ("7d", 17.25),
        ("spend", 105.5),
    ]
    assert all(
        item["machine"] is None
        and item["tokens_per_minute"] is None
        and item["projected_exhaustion_at"] is None
        for item in claude_blocks
    )
    assert report["blocks"][-1]["started_at"] is None
    assert not aggregate_blocks(engine, ReportFilters(machines=("local",)))["blocks"]
    codex_report = aggregate_blocks(engine, ReportFilters(providers=("codex",)))
    assert codex_report["blocks"] == report["blocks"][:1]

    from cli_consumption import sync

    transferred: list[dict[str, Any]] = []

    class SyncProbe:
        max_request_bytes = 32 * 1024 * 1024

        def __init__(self, *_: Any, **__: Any) -> None:
            pass

        def __enter__(self) -> SyncProbe:
            return self

        def __exit__(self, *_: Any) -> None:
            pass

        def require_idempotent_uploads(self) -> None:
            pass

        def send_snapshot(self, snapshot, **_: Any) -> dict[str, Any]:
            transferred.append(snapshot.to_dict())
            return {"run_id": "test", "received": 1, "written": 1, "skipped": 0}

    monkeypatch.setattr(sync, "SyncClient", SyncProbe)
    upload = CliRunner().invoke(
        app,
        ["upload-db", "--database", str(path), "--endpoint", "https://example.test"],
    )
    assert upload.exit_code == 0, upload.output
    assert (
        transferred == original == [item.to_dict() for item in extract_snapshots(path)]
    )
    assert len(transferred) == 2
    assert all(item["schema_version"] == 7 for item in transferred)
    assert len(transferred[0]["rate_limit_samples"]) == 1
    assert transferred[1]["git_commits"] == [git_commit]
    assert any("INSERT INTO" in statement for statement in statements)
    render = render_blocks(report, UTC)
    assert "claude · observed 5h quota" in render
    assert "claude · observed spend quota" in render
    traces = [
        str(_rows(path)),
        path.read_bytes().decode(errors="ignore"),
        default,
        recorded,
        render,
        json.dumps(report),
        upload.output,
        caplog.text,
        capsys.readouterr().err,
        json.dumps(transferred),
        *statements,
    ]
    for trace in traces:
        assert all(
            canary not in trace
            for canary in (CANARY, "987654.321", "888888.888", "987.65")
        )


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"used_percentage": 20},
        {"used_percentage": 20, "resets_at": "not a timestamp"},
        {"used_percentage": 20, "resets_at": 1},
        {"used_percentage": 20, "resets_at": 1e100},
        {"used_percentage": 20, "resets_at": 99_999_999_999},
        {"used_percentage": -1, "resets_at": 1_800_000_000},
        {"used_percentage": 101, "resets_at": 1_800_000_000},
        {"used_percentage": float("nan"), "resets_at": 1_800_000_000},
        {"used_percentage": True, "resets_at": 1_800_000_000},
        {"resets_at": 1_800_000_000},
    ],
)
def test_invalid_quota_does_not_write(tmp_path: Path, value: dict[str, Any]) -> None:
    path = tmp_path / "quota.sqlite"
    initialize_database(create_database_engine(path))
    now = datetime.fromtimestamp(1_799_999_900, UTC)
    _output(
        path, now, _stdin(rate_limits={"five_hour": value, "unknown": _window(now)})
    )
    assert not _rows(path)


def test_oversized_input_and_missing_database_are_safe(tmp_path: Path) -> None:
    path = tmp_path / "quota.sqlite"
    now = datetime.now(UTC)
    pending = _stdin(rate_limits={"five_hour": _window(now)})
    assert "5h 42%" in _output(path, now, pending)
    assert not path.exists()
    initialize_database(create_database_engine(path))
    oversized = _stdin(
        rate_limits={"five_hour": _window(now)},
        ignored=CANARY * statusline.MAX_STDIN_BYTES,
    )
    assert _output(path, now, oversized) == "\n"
    assert not _rows(path)


def test_purge_and_insert_rollback_together(tmp_path: Path) -> None:
    path = tmp_path / "quota.sqlite"
    initialize_database(create_database_engine(path))
    now = datetime.now(UTC)
    old = now - RETENTION - timedelta(seconds=1)
    _output(path, old, _stdin(rate_limits={"five_hour": _window(old)}))
    data = _stdin(rate_limits={"five_hour": _window(now), "seven_day": _window(now)})
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            f"""
            CREATE TRIGGER reject_purge BEFORE DELETE ON {QUOTA_TABLE}
            BEGIN SELECT RAISE(FAIL, '{CANARY}'); END
            """
        )
    outcome = _output(path, now, data)
    assert "5h 42%" in outcome and CANARY not in outcome
    assert [row[2] for row in _rows(path)] == [canonical_timestamp(old)]
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TRIGGER reject_purge")
    _output(path, now, data)
    assert [row[2] for row in _rows(path)] == [canonical_timestamp(now)] * 2


def test_parallel_processes_deduplicate_and_busy_writer_keeps_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    path = tmp_path / "quota.sqlite"
    initialize_database(create_database_engine(path))
    now = datetime.now(UTC).replace(second=20, microsecond=0)
    # Pin every command to the same observation minute even across a test runner pause.
    command = [
        _command("statusline")[0],
        "-c",
        "import sys; from datetime import datetime; "
        "from cli_consumption.statusline import main; "
        "raise SystemExit(main(sys.argv[2:], now=datetime.fromisoformat(sys.argv[1])))",
        now.isoformat(),
        *OPTIONS,
        "--record-quotas",
        "-d",
        str(path),
    ]
    data = _stdin(rate_limits={"five_hour": _window(now), "seven_day": _window(now)})

    def invoke(_: int) -> str:
        result = subprocess.run(  # noqa: S603 - fixed interpreter and arguments
            command,
            input=data,
            capture_output=True,
            check=True,
            env=_environment(tmp_path),
            timeout=10,
        )
        assert result.stderr == b""
        return result.stdout.decode()

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert all("5h 42%" in output for output in pool.map(invoke, range(16)))
    assert [row[1] for row in _rows(path)] == ["5h", "7d"]

    connect = sqlite3.connect
    busy_timeouts = []

    class ObservedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=(), /):
            if sql == "BEGIN IMMEDIATE":
                busy_timeouts.append(
                    super().execute("PRAGMA busy_timeout").fetchone()[0]
                )
            return super().execute(sql, parameters)

    def observe_write_connection(database, *args, **kwargs):
        if str(database).endswith("mode=rw"):
            return connect(database, *args, **kwargs, factory=ObservedConnection)
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(statusline_quota, "monotonic", lambda: 0.0)
    monkeypatch.setattr(sqlite3, "connect", observe_write_connection)
    later = now + timedelta(minutes=1)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert "5h 42%" in _output(path, later, data)
    assert busy_timeouts == [0]
    assert len(_rows(path)) == 2


@pytest.mark.parametrize("backend", ["sqlite", "unversioned-sqlite", "postgresql"])
@pytest.mark.parametrize("starting_revision", ["0012", "0013"])
def test_migration_constraints_reporting_and_maintenance(
    tmp_path: Path, backend: str, starting_revision: str
) -> None:
    from sqlalchemy.exc import IntegrityError

    sqlite = create_database_engine(tmp_path / "quota.sqlite")
    target = postgresql_engine() if backend == "postgresql" else nullcontext(sqlite)
    with target as engine:
        initialize_database(engine)
        downgrade_database(engine, starting_revision)
        previous_tables = inspect(engine).get_table_names()
        assert QUOTA_TABLE not in previous_tables
        assert ("git_commits" in previous_tables) == (starting_revision == "0013")
        now = datetime.now(UTC).replace(microsecond=0)
        git_cutoff = now.replace(minute=0, second=0)
        old_git = {
            "project": "synthetic",
            "fingerprint": "a" * 32,
            "committed_at": canonical_timestamp(git_cutoff - timedelta(days=1)),
            "additions": 1,
            "deletions": 0,
            "files_changed": 1,
        }
        live_git = {
            **old_git,
            "fingerprint": "b" * 32,
            "committed_at": canonical_timestamp(git_cutoff),
        }
        if starting_revision == "0013":
            with engine.begin() as connection:
                connection.execute(insert(GitCommit), [old_git, live_git])
        if backend == "unversioned-sqlite":
            with engine.begin() as connection:
                connection.execute(text("DROP TABLE alembic_version"))
        initialize_database(engine)
        assert not inspect(engine).get_foreign_keys(QUOTA_TABLE)
        if starting_revision == "0012":
            with engine.begin() as connection:
                connection.execute(insert(GitCommit), [old_git, live_git])

        def observation(when: datetime) -> dict[str, Any]:
            return {
                "minute": canonical_timestamp(when.replace(second=0)),
                "window": "5h",
                "observed_at": canonical_timestamp(when),
                "used_percent": 32.25,
                "resets_at": canonical_timestamp(when + timedelta(hours=1)),
            }

        with engine.begin() as connection:
            verify_current_database_schema(connection)
            connection.execute(
                insert(StatuslineQuotaObservation),
                [observation(now), observation(now - RETENTION)],
            )
        for invalid in (
            observation(now),
            {**observation(now), "window": "bogus"},
            {**observation(now), "window": "7d", "used_percent": 101},
            {**observation(now), "window": "7d", "resets_at": canonical_timestamp(now)},
        ):
            with pytest.raises(IntegrityError), engine.begin() as connection:
                connection.execute(insert(StatuslineQuotaObservation), invalid)
        assert (
            aggregate_blocks(engine, ReportFilters())["blocks"][0]["used_percent"]
            == 32.25
        )
        preview = retain_before(engine, git_cutoff)
        assert preview.statusline_quota_observations == preview.git_commits == 1
        with engine.connect() as connection:
            assert len(connection.execute(select(TABLE)).all()) == 2
            assert len(connection.execute(select(GitCommit.fingerprint)).all()) == 2
        applied = retain_before(engine, git_cutoff, apply=True)
        assert applied.statusline_quota_observations == applied.git_commits == 1
        with engine.connect() as connection:
            assert len(connection.execute(select(TABLE)).all()) == 1
        downgrade_database(engine, "0013")
        assert QUOTA_TABLE not in inspect(engine).get_table_names()
        with engine.connect() as connection:
            assert connection.scalars(select(GitCommit.fingerprint)).all() == ["b" * 32]
        downgrade_database(engine, "0012")
        assert "git_commits" not in inspect(engine).get_table_names()


@pytest.mark.parametrize("delay", ["open", "before_commit"])
def test_elapsed_write_budget_discards_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delay: str
) -> None:
    path = tmp_path / "quota.sqlite"
    initialize_database(create_database_engine(path))
    now = datetime.now(UTC)
    elapsed = 0.0
    connect = sqlite3.connect

    class DelayedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=(), /):
            nonlocal elapsed
            cursor = super().execute(sql, parameters)
            if delay == "before_commit" and sql.lstrip().startswith("DELETE"):
                elapsed = 0.2
            return cursor

    def delayed_connect(database, *args, **kwargs):
        nonlocal elapsed
        if not str(database).endswith("mode=rw"):
            return connect(database, *args, **kwargs)
        connection = connect(database, *args, **kwargs, factory=DelayedConnection)
        if delay == "open":
            elapsed = 0.2
        return connection

    monkeypatch.setattr(statusline_quota, "monotonic", lambda: elapsed)
    monkeypatch.setattr(sqlite3, "connect", delayed_connect)
    result = _output(path, now, _stdin(rate_limits={"five_hour": _window(now)}))
    assert "5h 42%" in result
    assert not _rows(path)


def test_spend_resets_include_date_after_today(tmp_path: Path) -> None:
    path = tmp_path / "quota.sqlite"
    now = datetime(2026, 12, 4, 13, tzinfo=UTC)
    for days, expected_date in ((7, "2026-12-11"), (28, "2027-01-01")):
        data = _stdin(rate_limits={"spend_limit": _window(now, 42, days * 24)})
        assert f"spend 42% ({expected_date} 13:00)" in _output(path, now, data)
    today = _stdin(rate_limits={"spend_limit": _window(now, 42, 1)})
    assert "spend 42% (14:00)" in _output(path, now, today)
