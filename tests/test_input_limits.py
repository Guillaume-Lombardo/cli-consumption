import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing, contextmanager, nullcontext
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from cli_consumption.adapters import _shared
from cli_consumption.adapters._shared import (
    ProviderDataLimitError,
    ProviderInputBudget,
    ProviderSQLiteSourceError,
    ensure_provider_sqlite_fields,
    iter_bounded_jsonl_bytes,
    iter_bounded_prefix_bytes,
    open_provider_sqlite,
    read_bounded_bytes,
)
from cli_consumption.models import Snapshot, SnapshotValidationError


def test_monolithic_provider_files_are_read_with_a_hard_limit(tmp_path: Path) -> None:
    path = tmp_path / "session.json"
    path.write_bytes(b"12345")

    assert read_bounded_bytes(path, maximum=5) == b"12345"
    with pytest.raises(ProviderDataLimitError, match="provider_file_too_large"):
        read_bounded_bytes(path, maximum=4)


def test_provider_read_without_read_ahead_stops_at_the_sentinel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "session.json"
    path.write_bytes(b"x" * 10_000)
    position = None
    open_file = _shared._open_provider_file

    @contextmanager
    def observe(candidate: Path):
        nonlocal position
        with open_file(candidate) as handle:
            try:
                yield handle
            finally:
                position = os.lseek(handle.fileno(), 0, os.SEEK_CUR)

    monkeypatch.setattr(_shared, "_open_provider_file", observe)
    budget = ProviderInputBudget(max_read_bytes=3)
    with pytest.raises(ProviderDataLimitError, match="provider_file_too_large"):
        read_bounded_bytes(path, budget, maximum=2, read_ahead=False)
    assert position == budget.file_bytes == 3


def test_provider_read_without_read_ahead_counts_bytes_before_io_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class InterruptedStream:
        def __init__(self) -> None:
            self.blocks = iter([b"12"])

        def read1(self, size: int) -> bytes:
            block = next(self.blocks, None)
            if block is None:
                raise OSError("synthetic read failure")
            return block

    monkeypatch.setattr(
        _shared, "_open_provider_file", lambda _path: nullcontext(InterruptedStream())
    )
    budget = ProviderInputBudget(max_read_bytes=5)
    with pytest.raises(OSError, match="synthetic read failure"):
        read_bounded_bytes(tmp_path / "ignored", budget, maximum=4, read_ahead=False)
    assert budget.file_bytes == 2


def test_jsonl_lines_are_read_with_a_hard_limit(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    path.write_bytes(b"1234\n12\n")

    assert list(iter_bounded_jsonl_bytes(path, maximum_line=5)) == [b"1234\n", b"12\n"]
    with pytest.raises(ProviderDataLimitError, match="provider_line_too_large"):
        list(iter_bounded_jsonl_bytes(path, maximum_line=4))
    with pytest.raises(ProviderDataLimitError, match="provider_file_too_large"):
        list(iter_bounded_jsonl_bytes(path, maximum_file=6))


def test_jsonl_counts_growth_and_the_final_line(tmp_path: Path) -> None:
    path = tmp_path / "growing.jsonl"
    path.write_bytes(b"1\n")
    lines = iter_bounded_jsonl_bytes(path, maximum_file=6)
    assert next(lines) == b"1\n"
    with path.open("ab") as handle:
        handle.write(b"23456")
    with pytest.raises(ProviderDataLimitError) as error:
        next(lines)
    assert str(error.value) == "provider_file_too_large"

    exact = tmp_path / "exact.jsonl"
    exact.write_bytes(b"1234")
    assert list(iter_bounded_jsonl_bytes(exact, maximum_line=4, maximum_file=4)) == [
        b"1234"
    ]


@pytest.mark.parametrize("size", [0, -1])
def test_nonpositive_prefix_does_not_open_file(tmp_path: Path, size: int) -> None:
    budget = ProviderInputBudget()
    path = tmp_path / "missing.jsonl"

    assert list(iter_bounded_prefix_bytes(path, size, budget, maximum=10)) == []
    assert budget.file_bytes == 0


def test_prefix_rejects_size_above_remaining_file_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("cli_consumption.adapters._shared.MAX_PROVIDER_READ_BYTES", 10)
    budget = ProviderInputBudget()
    budget.file_data(9)
    path = tmp_path / "missing.jsonl"

    with pytest.raises(ProviderDataLimitError, match="provider_read_limit_exceeded"):
        list(iter_bounded_prefix_bytes(path, 2, budget, maximum=10))
    assert budget.remaining_file_bytes() == 1


def test_provider_reads_are_bounded_by_the_remaining_collection_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class RecordingStream:
        def __init__(self) -> None:
            self.read_sizes: list[int] = []
            self.readline_sizes: list[int] = []

        def read(self, size: int) -> bytes:
            self.read_sizes.append(size)
            return b"x" * size

        def readline(self, size: int) -> bytes:
            self.readline_sizes.append(size)
            return b"x" * size

    monkeypatch.setattr("cli_consumption.adapters._shared.MAX_PROVIDER_READ_BYTES", 10)

    stream = RecordingStream()
    monkeypatch.setattr(
        "cli_consumption.adapters._shared._open_provider_file",
        lambda _path: nullcontext(stream),
    )
    budget = ProviderInputBudget()
    budget.file_data(7)
    with pytest.raises(ProviderDataLimitError, match="provider_read_limit_exceeded"):
        read_bounded_bytes(tmp_path / "ignored", budget, maximum=100)
    assert stream.read_sizes == [4]

    stream = RecordingStream()
    monkeypatch.setattr(
        "cli_consumption.adapters._shared._open_provider_file",
        lambda _path: nullcontext(stream),
    )
    budget = ProviderInputBudget()
    budget.file_data(7)
    with pytest.raises(ProviderDataLimitError, match="provider_read_limit_exceeded"):
        next(
            iter_bounded_jsonl_bytes(
                tmp_path / "ignored", budget, maximum_line=100, maximum_file=100
            )
        )
    assert stream.readline_sizes == [4]


def test_candidate_budget_is_generic_and_shared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("cli_consumption.adapters._shared.MAX_PROVIDER_CANDIDATES", 2)
    budget = ProviderInputBudget()
    budget.sorted_paths([tmp_path / "a"])
    with pytest.raises(ProviderDataLimitError) as error:
        budget.sorted_paths([tmp_path / "b", tmp_path / "secret-canary"])
    assert str(error.value) == "provider_candidate_limit_exceeded"
    assert "secret-canary" not in str(error.value)


def test_file_byte_budget_is_shared_across_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    first.write_bytes(b"123")
    second.write_bytes(b"456")
    monkeypatch.setattr("cli_consumption.adapters._shared.MAX_PROVIDER_READ_BYTES", 5)
    budget = ProviderInputBudget()
    assert read_bounded_bytes(first, budget) == b"123"
    with pytest.raises(ProviderDataLimitError) as error:
        read_bounded_bytes(second, budget)
    assert str(error.value) == "provider_read_limit_exceeded"


def test_sqlite_budgets_use_generic_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "secret-canary.sqlite"
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE values_table (payload TEXT)")
    connection.commit()
    connection.close()
    monkeypatch.setattr("cli_consumption.adapters._shared.MAX_PROVIDER_SQLITE_BYTES", 3)
    budget = ProviderInputBudget()
    with (
        pytest.raises(ProviderDataLimitError) as file_error,
        open_provider_sqlite(database, budget),
    ):
        pass
    assert str(file_error.value) == "provider_sqlite_file_too_large"
    assert "secret-canary" not in str(file_error.value)

    budget = ProviderInputBudget()
    monkeypatch.setattr("cli_consumption.adapters._shared.MAX_PROVIDER_SQLITE_ROWS", 1)
    with pytest.raises(ProviderDataLimitError) as row_error:
        list(budget.rows([("safe",), ("secret-canary",)]))
    assert str(row_error.value) == "provider_sqlite_row_limit_exceeded"

    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_SQLITE_FIELD_BYTES", 3
    )
    with pytest.raises(ProviderDataLimitError) as field_error:
        budget.json_field("secret-canary")
    assert str(field_error.value) == "provider_sqlite_field_too_large"
    assert "secret-canary" not in str(field_error.value)

    cumulative = ProviderInputBudget()
    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_SQLITE_FIELD_BYTES", 10
    )
    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_SQLITE_FIELDS_BYTES", 5
    )
    cumulative.json_field("abc")
    with pytest.raises(ProviderDataLimitError) as cumulative_error:
        cumulative.json_field("def")
    assert str(cumulative_error.value) == "provider_sqlite_fields_too_large"


def test_sqlite_limit_rejects_large_fields_and_closes_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "large.sqlite"
    writer = sqlite3.connect(database)
    writer.execute("CREATE TABLE records (payload TEXT)")
    writer.execute("INSERT INTO records VALUES (?)", ("x" * 2048,))
    writer.commit()
    writer.close()
    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_SQLITE_FIELD_BYTES", 1024
    )
    with (
        pytest.raises(ProviderDataLimitError) as error,
        open_provider_sqlite(database, ProviderInputBudget()) as connection,
    ):
        ensure_provider_sqlite_fields(connection, [("records", "payload")])
    assert str(error.value) == "provider_sqlite_field_too_large"
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")


def test_sqlite_field_limit_can_be_scoped_to_one_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "scoped.sqlite"
    writer = sqlite3.connect(database)
    writer.execute("CREATE TABLE records (session_id TEXT, payload TEXT)")
    writer.execute("INSERT INTO records VALUES ('other', ?)", ("x" * 2048,))
    writer.execute("INSERT INTO records VALUES ('wanted', 'small')")
    writer.commit()
    writer.close()
    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_SQLITE_FIELD_BYTES", 1024
    )
    with open_provider_sqlite(database, ProviderInputBudget()) as connection:
        ensure_provider_sqlite_fields(
            connection, [("records", "payload")], where_equals=("session_id", "wanted")
        )
        with pytest.raises(ProviderDataLimitError, match="field_too_large"):
            ensure_provider_sqlite_fields(
                connection,
                [("records", "payload")],
                where_equals=("session_id", "other"),
            )
        with pytest.raises(ValueError, match="invalid_sqlite_field_check"):
            ensure_provider_sqlite_fields(
                connection,
                [("records", "payload")],
                where_equals=('session_id"; --', "wanted"),
            )


def test_sqlite_field_limit_applies_to_each_field_not_the_whole_row(
    tmp_path: Path,
) -> None:
    database = tmp_path / "two-fields.sqlite"
    value = "x" * (5 * 1024 * 1024)
    writer = sqlite3.connect(database)
    writer.execute("CREATE TABLE records (first TEXT, second TEXT)")
    writer.execute("INSERT INTO records VALUES (?, ?)", (value, value))
    writer.commit()
    writer.close()

    budget = ProviderInputBudget()
    with open_provider_sqlite(database, budget) as connection:
        ensure_provider_sqlite_fields(
            connection, [("records", "first"), ("records", "second")]
        )
        row = connection.execute("SELECT first, second FROM records").fetchone()
        assert row is not None
        assert len(budget.json_field(row[0])) == 5 * 1024 * 1024
        assert len(budget.json_field(row[1])) == 5 * 1024 * 1024


def test_sqlite_budget_includes_live_wal_and_shm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "wal.sqlite"
    writer = sqlite3.connect(database)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE records (payload TEXT)")
    writer.execute("INSERT INTO records VALUES ('safe')")
    writer.commit()
    wal = Path(f"{database}-wal")
    shm = Path(f"{database}-shm")
    assert wal.is_file() and shm.is_file()
    total = database.stat().st_size + wal.stat().st_size + shm.stat().st_size
    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_SQLITE_BYTES", total - 1
    )
    with (
        pytest.raises(ProviderDataLimitError, match="provider_sqlite_file_too_large"),
        open_provider_sqlite(database, ProviderInputBudget()),
    ):
        pass
    writer.close()


@pytest.mark.parametrize("live_wal", [False, True])
def test_sqlite_reads_wal_database_without_creating_sidecars(
    tmp_path: Path, live_wal: bool
) -> None:
    database = tmp_path / "source.sqlite"
    wal = Path(f"{database}-wal")
    shm = Path(f"{database}-shm")
    with closing(sqlite3.connect(database)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE records (payload TEXT)")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("INSERT INTO records VALUES ('safe')")
        writer.commit()

        if live_wal:
            assert wal.stat().st_size > 0
            assert shm.is_file()
        else:
            writer.close()
            assert set(tmp_path.iterdir()) == {database}

        before = set(tmp_path.iterdir())
        with open_provider_sqlite(database, ProviderInputBudget()) as reader:
            if live_wal:
                # The reader must already hold its snapshot before its first query.
                writer.execute("INSERT INTO records VALUES ('later')")
                writer.commit()
            assert reader.execute("SELECT payload FROM records").fetchall() == [
                ("safe",)
            ]
            assert set(tmp_path.iterdir()) == before
        assert set(tmp_path.iterdir()) == before


_WAL_WRITER_SCRIPT = """
import os
import sqlite3
import sys

db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA wal_autocheckpoint=0")
db.execute("CREATE TABLE records (payload TEXT)")
db.commit()
db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
db.execute("INSERT INTO records VALUES ('safe')")
if sys.argv[2] == "growing":
    db.execute("CREATE TABLE checkpoint_growth (id INTEGER)")
db.commit()
print("ready", flush=True)
if sys.argv[2] == "crash":
    os._exit(0)
sys.stdin.read()
db.close()
"""


@pytest.mark.parametrize("crashed", [False, True])
def test_sqlite_reads_wal_without_changing_shared_memory(
    tmp_path: Path, crashed: bool
) -> None:
    database = tmp_path / "source.sqlite"
    # A separate process prevents SQLite from reusing the writer's SHM mapping.
    mode = "crash" if crashed else "live"
    with subprocess.Popen(  # noqa: S603 - Fixed script using a synthetic database.
        [sys.executable, "-c", _WAL_WRITER_SCRIPT, str(database), mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as writer:
        try:
            assert writer.stdout is not None
            assert writer.stdout.readline().strip() == "ready"
            if crashed:
                assert writer.wait(timeout=10) == 0
                copy = tmp_path / "copy.sqlite"
                for suffix in ("", "-wal", "-shm"):
                    shutil.copyfile(f"{database}{suffix}", f"{copy}{suffix}")
                database = copy
            else:
                assert writer.poll() is None

            shm = Path(f"{database}-shm")
            before = sha256(shm.read_bytes()).digest()
            with open_provider_sqlite(database, ProviderInputBudget()) as reader:
                assert reader.execute("SELECT payload FROM records").fetchall() == [
                    ("safe",)
                ]
            assert sha256(shm.read_bytes()).digest() == before
        finally:
            writer.communicate(timeout=10)


@pytest.mark.parametrize("page_size", [4096, 65536])
def test_sqlite_reads_binary_header_with_dos_eof_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, page_size: int
) -> None:
    database = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(database)) as writer:
        writer.execute(f"PRAGMA page_size={page_size}")
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA application_id=26")
        writer.execute("CREATE TABLE records (payload TEXT)")
        writer.execute("INSERT INTO records VALUES ('safe')")
        writer.commit()
    header = database.read_bytes()[:100]
    assert int.from_bytes(header[16:18], "big") == (
        1 if page_size == 65536 else page_size
    )
    assert header[68:72] == b"\x00\x00\x00\x1a"
    Path(f"{database}-wal").touch()

    real_open = os.open
    native_binary = getattr(os, "O_BINARY", 0)
    binary_flag = native_binary or 1 << 29
    monkeypatch.setattr(os, "O_BINARY", binary_flag, raising=False)

    def open_binary(path, flags, *args, **kwargs):
        assert flags & binary_flag
        if not native_binary:
            flags &= ~binary_flag
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_binary)
    with open_provider_sqlite(database, ProviderInputBudget()) as reader:
        assert reader.execute("SELECT payload FROM records").fetchall() == [("safe",)]


def test_sqlite_reports_readonly_wal_open_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "source.sqlite"
    connect = sqlite3.connect

    class RefusedRead(sqlite3.Connection):
        def execute(self, sql, parameters=(), /):
            if sql == "SELECT 1 FROM sqlite_schema LIMIT 1":
                raise sqlite3.OperationalError("private-canary")
            return super().execute(sql, parameters)

    with closing(connect(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE records (payload TEXT)")
        writer.commit()
        shm = Path(f"{database}-shm")
        before = sha256(shm.read_bytes()).digest()

        def readonly_connection(database_uri: str, **kwargs):
            assert database_uri.endswith("?mode=ro&readonly_shm=1")
            return connect(database_uri, factory=RefusedRead, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", readonly_connection)
        with (
            pytest.raises(
                ProviderSQLiteSourceError,
                match=r"^provider_sqlite_wal_read_unavailable$",
            ),
            open_provider_sqlite(database, ProviderInputBudget()),
        ):
            pytest.fail("SQLite refused the read-only WAL snapshot")
        assert sha256(shm.read_bytes()).digest() == before


def test_sqlite_refuses_closed_wal_pair_before_first_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "source.sqlite"
    connect = sqlite3.connect
    with closing(connect(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE records (payload TEXT)")
        writer.commit()
        assert Path(f"{database}-wal").is_file()
        assert Path(f"{database}-shm").is_file()

        def close_writer_then_connect(database_arg: str, **kwargs):
            writer.close()
            assert set(tmp_path.iterdir()) == {database}
            return connect(database_arg, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", close_writer_then_connect)
        with (
            pytest.raises(
                ProviderSQLiteSourceError, match=r"^provider_sqlite_source_changed$"
            ),
            open_provider_sqlite(database, ProviderInputBudget()),
        ):
            pytest.fail("The inventoried WAL pair disappeared")
        assert set(tmp_path.iterdir()) == {database}


def _sqlite_file_state(path: Path) -> tuple[bytes, int, int, int, int, int]:
    metadata = path.stat()
    return (
        path.read_bytes(),
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_mode,
        metadata.st_uid,
        metadata.st_gid,
    )


_unix_permissions = pytest.mark.skipif(os.name != "posix", reason="Unix permissions")


def _simulate_root_sqlite_metadata(
    monkeypatch: pytest.MonkeyPatch, path: Path, **changes: int
) -> None:
    identity = path.stat()
    fstat = os.fstat

    def adjusted_fstat(descriptor: int):
        metadata = fstat(descriptor)
        if (metadata.st_dev, metadata.st_ino) != (identity.st_dev, identity.st_ino):
            return metadata
        fields = {
            field: getattr(metadata, field)
            for field in (
                "st_dev",
                "st_ino",
                "st_mode",
                "st_size",
                "st_mtime_ns",
                "st_ctime_ns",
                "st_uid",
                "st_gid",
            )
        }
        fields.update(changes)
        return Mock(spec=os.stat_result, **fields)

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "fstat", adjusted_fstat)


@_unix_permissions
@pytest.mark.parametrize(
    "close_before",
    ["BEGIN", "SELECT 1 FROM sqlite_schema LIMIT 1"],
    ids=["before-final-check", "before-schema-read"],
)
def test_sqlite_handles_last_wal_writer_closing_during_snapshot_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, close_before: str
) -> None:
    database = tmp_path / "source.sqlite"
    wal = Path(f"{database}-wal")
    shm = Path(f"{database}-shm")
    connect = sqlite3.connect
    after_writer = None
    files_after_schema = None

    with subprocess.Popen(  # noqa: S603 - Fixed script using a synthetic database.
        [sys.executable, "-c", _WAL_WRITER_SCRIPT, str(database), "growing"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as writer:
        try:
            assert writer.stdout is not None
            assert writer.stdout.readline().strip() == "ready"
            assert set(tmp_path.iterdir()) == {database, wal, shm}
            before_size = database.stat().st_size
            monkeypatch.setattr(
                _shared,
                "MAX_PROVIDER_SQLITE_BYTES",
                sum(path.stat().st_size for path in tmp_path.iterdir()),
            )

            class ClosingWriter(sqlite3.Connection):
                def execute(self, sql, parameters=(), /):
                    nonlocal after_writer, files_after_schema
                    if sql != close_before:
                        return super().execute(sql, parameters)
                    assert writer.poll() is None
                    writer.communicate(timeout=10)
                    assert writer.returncode == 0
                    assert set(tmp_path.iterdir()) == {database}
                    assert database.stat().st_size > before_size
                    # Capture the state after the writer's checkpoint.
                    after_writer = _sqlite_file_state(database)
                    try:
                        return super().execute(sql, parameters)
                    finally:
                        if sql != "BEGIN":
                            files_after_schema = set(tmp_path.iterdir())

            def connect_with_writer(database_uri: str, **kwargs):
                assert database_uri.endswith("?mode=ro&readonly_shm=1")
                return connect(database_uri, factory=ClosingWriter, **kwargs)

            monkeypatch.setattr(sqlite3, "connect", connect_with_writer)
            with (
                pytest.raises(
                    ProviderSQLiteSourceError, match=r"^provider_sqlite_source_changed$"
                ),
                open_provider_sqlite(database, ProviderInputBudget()),
            ):
                pytest.fail("The last writer closed before the snapshot was pinned")
        finally:
            if writer.poll() is None:
                writer.communicate(timeout=10)

    remaining = set(tmp_path.iterdir())
    assert remaining == {database} or (
        close_before != "BEGIN"
        and remaining == {database, wal}
        and wal.stat().st_size == 0
    )
    if close_before != "BEGIN":
        assert remaining == files_after_schema
    assert _sqlite_file_state(database) == after_writer

    def connect_for_retry(database_uri: str, **kwargs):
        assert database_uri.endswith("?mode=ro&immutable=1")
        return connect(database_uri, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect_for_retry)
    with open_provider_sqlite(database, ProviderInputBudget()) as reader:
        assert reader.execute("SELECT payload FROM records").fetchall() == [("safe",)]
    assert set(tmp_path.iterdir()) == remaining
    assert not wal.exists() or wal.stat().st_size == 0
    assert _sqlite_file_state(database) == after_writer


@pytest.mark.parametrize(
    ("layout", "mismatched_suffix"),
    [
        ("wal_read_version", None),
        ("shm_only", None),
        ("empty_wal", None),
        ("empty_wal_and_shm", None),
        pytest.param("empty_wal_and_shm", "-wal", marks=_unix_permissions),
        pytest.param("empty_wal_and_shm", "-shm", marks=_unix_permissions),
    ],
)
def test_sqlite_reads_wal_with_empty_or_missing_sidecars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
    mismatched_suffix: str | None,
) -> None:
    database = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE records (payload TEXT)")
        writer.execute("INSERT INTO records VALUES ('safe')")
        writer.commit()

    if layout == "wal_read_version":
        with database.open("r+b") as handle:
            handle.seek(18)
            assert handle.read(2) == b"\x02\x02"
            handle.seek(18)
            handle.write(b"\x01\x02")
    else:
        suffix = "-shm" if layout == "shm_only" else "-wal"
        Path(f"{database}{suffix}").touch()
        if layout == "empty_wal_and_shm":
            Path(f"{database}-shm").touch()
    if layout == "empty_wal_and_shm" and os.name == "posix":
        for path in tmp_path.iterdir():
            path.chmod(0o644)
    if mismatched_suffix is not None:
        Path(f"{database}{mismatched_suffix}").chmod(0o600)
    before = {path: _sqlite_file_state(path) for path in tmp_path.iterdir()}
    locked = layout == "empty_wal_and_shm" and mismatched_suffix is None
    expected_mode = "readonly_shm=1" if locked else "immutable=1"
    connect = sqlite3.connect

    def connect_with_expected_mode(database_uri: str, **kwargs):
        assert database_uri.endswith(f"?mode=ro&{expected_mode}")
        return connect(database_uri, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect_with_expected_mode)
    with open_provider_sqlite(database, ProviderInputBudget()) as reader:
        assert reader.execute("SELECT payload FROM records").fetchall() == [("safe",)]
        assert {path: _sqlite_file_state(path) for path in tmp_path.iterdir()} == before
    assert {path: _sqlite_file_state(path) for path in tmp_path.iterdir()} == before


@pytest.mark.parametrize(
    "layout",
    [
        "missing",
        "matching",
        pytest.param("shm_mode_mismatch", marks=_unix_permissions),
        pytest.param("shm_owner_mismatch", marks=_unix_permissions),
        pytest.param("wal_owner_mismatch", marks=_unix_permissions),
        pytest.param("shm_special_bits", marks=_unix_permissions),
        pytest.param("wal_special_bits", marks=_unix_permissions),
        pytest.param("base_mode_zero", marks=_unix_permissions),
        pytest.param("base_mode_zero_wal_bits", marks=_unix_permissions),
        pytest.param("base_mode_zero_shm_bits", marks=_unix_permissions),
    ],
)
def test_sqlite_reads_nonempty_wal_with_compatible_shm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    database = tmp_path / "source.sqlite"
    copy = tmp_path / "copy.sqlite"
    copy_wal = Path(f"{copy}-wal")
    copy_shm = Path(f"{copy}-shm")
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE records (payload TEXT)")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("INSERT INTO records VALUES ('safe')")
        writer.commit()
        copy.write_bytes(database.read_bytes())
        copy_wal.write_bytes(Path(f"{database}-wal").read_bytes())
    assert copy_wal.stat().st_size > 0
    with closing(
        sqlite3.connect(f"{copy.as_uri()}?mode=ro&immutable=1", uri=True)
    ) as db:
        assert db.execute("SELECT payload FROM records").fetchall() == []
    if layout != "missing":
        copy_shm.write_bytes(b"")
        if os.name == "posix":
            for path in (copy, copy_wal, copy_shm):
                path.chmod(0o644)
    if layout == "shm_mode_mismatch":
        copy_shm.chmod(0o600)
    special_bits_file = {
        "shm_special_bits": copy_shm,
        "wal_special_bits": copy_wal,
        "base_mode_zero_wal_bits": copy_wal,
        "base_mode_zero_shm_bits": copy_shm,
    }.get(layout)
    if special_bits_file is not None:
        for path in (copy, copy_wal, copy_shm):
            path.chmod(0o755)
        special_bits_file.chmod(0o6755)
        assert special_bits_file.stat().st_mode & 0o6000 == 0o6000
        monkeypatch.setattr(os, "geteuid", lambda: 0)
    zero_mode = layout.startswith("base_mode_zero")
    if zero_mode or layout in ("shm_owner_mismatch", "wal_owner_mismatch"):
        changed_file = (
            copy
            if zero_mode
            else (copy_shm if layout == "shm_owner_mismatch" else copy_wal)
        )
        if zero_mode:
            _simulate_root_sqlite_metadata(
                monkeypatch, changed_file, st_mode=stat.S_IFREG
            )
        else:
            _simulate_root_sqlite_metadata(
                monkeypatch, changed_file, st_uid=changed_file.stat().st_uid + 1
            )
    before = {path: _sqlite_file_state(path) for path in tmp_path.iterdir()}

    if layout in ("matching", "base_mode_zero", "base_mode_zero_wal_bits"):
        with open_provider_sqlite(copy, ProviderInputBudget()) as reader:
            assert reader.execute("SELECT payload FROM records").fetchall() == [
                ("safe",)
            ]
    else:
        code = (
            "provider_sqlite_wal_missing_shm"
            if layout == "missing"
            else "provider_sqlite_wal_read_unavailable"
        )

        def unexpected_connect(*args, **kwargs):
            pytest.fail("SQLite must not open the unsafe WAL layout")

        monkeypatch.setattr(sqlite3, "connect", unexpected_connect)
        with (
            pytest.raises(ProviderSQLiteSourceError, match=rf"^{code}$"),
            open_provider_sqlite(copy, ProviderInputBudget()),
        ):
            pytest.fail("A nonempty WAL needs a compatible SHM sidecar")
    assert {path: _sqlite_file_state(path) for path in tmp_path.iterdir()} == before


@_unix_permissions
def test_sqlite_rechecks_sidecar_mode_before_first_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "source.sqlite"
    connect = sqlite3.connect
    with closing(connect(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE records (payload TEXT)")
    wal = Path(f"{database}-wal")
    shm = Path(f"{database}-shm")
    wal.touch()
    shm.touch()
    for path in (database, wal, shm):
        path.chmod(0o644)
    before = {path: _sqlite_file_state(path) for path in tmp_path.iterdir()}

    def connect_then_change_mode(database_uri: str, **kwargs):
        connection = connect(database_uri, **kwargs)
        shm.chmod(0o600)
        before[shm] = _sqlite_file_state(shm)
        return connection

    monkeypatch.setattr(sqlite3, "connect", connect_then_change_mode)
    with (
        pytest.raises(
            ProviderSQLiteSourceError, match=r"^provider_sqlite_wal_read_unavailable$"
        ),
        open_provider_sqlite(database, ProviderInputBudget()),
    ):
        pytest.fail("A sidecar mode change must be caught before SQLite reads")
    assert {path: _sqlite_file_state(path) for path in tmp_path.iterdir()} == before


@pytest.mark.parametrize(
    ("wal_data", "journal_data", "expected_error"),
    [
        (None, b"", None),
        (None, b"synthetic rollback journal", "provider_sqlite_source_changed"),
        (b"", b"", None),
        (b"", b"synthetic rollback journal", "provider_sqlite_source_changed"),
        (b"synthetic WAL", b"", "provider_sqlite_wal_missing_shm"),
    ],
)
def test_sqlite_reads_closed_wal_only_with_an_empty_rollback_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wal_data: bytes | None,
    journal_data: bytes,
    expected_error: str | None,
) -> None:
    database = tmp_path / "source.sqlite"
    connect = sqlite3.connect
    with closing(connect(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE records (payload TEXT)")
        writer.execute("INSERT INTO records VALUES ('safe')")
        writer.commit()
    journal = Path(f"{database}-journal")
    journal.write_bytes(journal_data)
    assert set(tmp_path.iterdir()) == {database, journal}
    if wal_data is not None:
        Path(f"{database}-wal").write_bytes(wal_data)
    before = {path: _sqlite_file_state(path) for path in tmp_path.iterdir()}

    def connect_immutable(database_uri: str, **kwargs):
        assert expected_error is None
        assert database_uri.endswith("?mode=ro&immutable=1")
        return connect(database_uri, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect_immutable)
    if expected_error is not None:
        with (
            pytest.raises(ProviderSQLiteSourceError, match=rf"^{expected_error}$"),
            open_provider_sqlite(database, ProviderInputBudget()),
        ):
            pytest.fail("An immutable read would ignore a nonempty rollback journal")
    else:
        with open_provider_sqlite(database, ProviderInputBudget()) as reader:
            assert reader.execute("SELECT payload FROM records").fetchall() == [
                ("safe",)
            ]
    assert {path: _sqlite_file_state(path) for path in tmp_path.iterdir()} == before


@_unix_permissions
@pytest.mark.parametrize(
    ("owner_field", "after_connect", "base_mode_zero"),
    [
        (None, False, False),
        ("st_uid", False, False),
        ("st_gid", False, False),
        ("st_uid", True, False),
        ("st_uid", False, True),
    ],
)
def test_sqlite_checks_rollback_journal_ownership_as_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner_field: str | None,
    after_connect: bool,
    base_mode_zero: bool,
) -> None:
    database = tmp_path / "source.sqlite"
    connect = sqlite3.connect
    with closing(connect(database)) as writer:
        assert writer.execute("PRAGMA journal_mode=PERSIST").fetchone() == ("persist",)
        writer.execute("CREATE TABLE records (payload TEXT)")
        writer.execute("INSERT INTO records VALUES ('safe')")
        writer.commit()
    journal = Path(f"{database}-journal")
    assert set(tmp_path.iterdir()) == {database, journal}
    assert journal.stat().st_size > 0
    before = {path: _sqlite_file_state(path) for path in tmp_path.iterdir()}

    def change_journal_owner():
        assert owner_field is not None
        _simulate_root_sqlite_metadata(
            monkeypatch,
            journal,
            **{owner_field: getattr(journal.stat(), owner_field) + 1},
        )

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    if owner_field is not None and not after_connect:
        change_journal_owner()
    if base_mode_zero:
        _simulate_root_sqlite_metadata(monkeypatch, database, st_mode=stat.S_IFREG)
    expect_refusal = owner_field is not None and not base_mode_zero

    def connect_locked(database_uri: str, **kwargs):
        assert not expect_refusal or after_connect
        assert database_uri.endswith("?mode=ro&readonly_shm=1")
        connection = connect(database_uri, **kwargs)
        if after_connect:
            change_journal_owner()
        return connection

    monkeypatch.setattr(sqlite3, "connect", connect_locked)
    if not expect_refusal:
        with open_provider_sqlite(database, ProviderInputBudget()) as reader:
            assert reader.execute("SELECT payload FROM records").fetchall() == [
                ("safe",)
            ]
    else:
        with (
            pytest.raises(
                ProviderSQLiteSourceError,
                match=r"^provider_sqlite_journal_read_unavailable$",
            ),
            open_provider_sqlite(database, ProviderInputBudget()),
        ):
            pytest.fail("The rollback journal ownership does not match the database")
    assert {path: _sqlite_file_state(path) for path in tmp_path.iterdir()} == before


@pytest.mark.parametrize("sidecar_suffix", ["-wal", "-shm", "-journal"])
def test_sqlite_rejects_sidecar_appearing_during_immutable_read(
    tmp_path: Path, sidecar_suffix: str
) -> None:
    database = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE records (payload TEXT)")

    with (
        pytest.raises(
            ProviderSQLiteSourceError, match=r"^provider_sqlite_source_changed$"
        ),
        open_provider_sqlite(database, ProviderInputBudget()) as reader,
    ):
        reader.execute("SELECT payload FROM records").fetchall()
        Path(f"{database}{sidecar_suffix}").touch()


def test_sqlite_pins_rollback_snapshot_before_wal_transition(tmp_path: Path) -> None:
    database = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(database, timeout=0)) as writer:
        writer.execute("CREATE TABLE records (payload TEXT)")
        with open_provider_sqlite(database, ProviderInputBudget()) as reader:
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                writer.execute("PRAGMA journal_mode=WAL").fetchone()
            assert reader.execute("SELECT * FROM records").fetchall() == []
            assert set(tmp_path.iterdir()) == {database}


def test_sqlite_refuses_wal_transition_during_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "source.sqlite"
    connect = sqlite3.connect
    with closing(connect(database)) as writer:
        writer.execute("CREATE TABLE records (payload TEXT)")

    def switch_to_wal_then_connect(database_uri: str, **kwargs):
        with closing(connect(database)) as writer:
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        assert set(tmp_path.iterdir()) == {database}
        return connect(database_uri, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", switch_to_wal_then_connect)
    with (
        pytest.raises(
            ProviderSQLiteSourceError, match=r"^provider_sqlite_source_changed$"
        ),
        open_provider_sqlite(database, ProviderInputBudget()),
    ):
        pytest.fail("The database changed journal modes during connection setup")
    assert set(tmp_path.iterdir()) == {database}


@pytest.mark.parametrize("wal_creation_denied", [False, True])
def test_sqlite_reports_wal_transition_after_header_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wal_creation_denied: bool
) -> None:
    database = tmp_path / "source.sqlite"
    connect = sqlite3.connect
    with closing(connect(database)) as writer:
        writer.execute("CREATE TABLE records (payload TEXT)")
        writer.execute("INSERT INTO records VALUES ('safe')")
        writer.commit()
    after_transition = None
    files_on_failure = None

    class LateTransition(sqlite3.Connection):
        def execute(self, sql, parameters=(), /):
            nonlocal after_transition, files_on_failure
            if sql == "BEGIN":
                with closing(connect(database)) as writer:
                    assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == (
                        "wal",
                    )
                assert set(tmp_path.iterdir()) == {database}
                after_transition = database.read_bytes()
            try:
                if wal_creation_denied and sql == "SELECT 1 FROM sqlite_schema LIMIT 1":
                    # Simulate SQLite failing to create the WAL.
                    raise sqlite3.OperationalError(
                        "attempt to write a readonly database"
                    )
                return super().execute(sql, parameters)
            except sqlite3.DatabaseError:
                files_on_failure = set(tmp_path.iterdir())
                raise

    def connect_with_transition(database_uri: str, **kwargs):
        return connect(database_uri, factory=LateTransition, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect_with_transition)
    with (
        pytest.raises(
            ProviderSQLiteSourceError, match=r"^provider_sqlite_source_changed$"
        ),
        open_provider_sqlite(database, ProviderInputBudget()),
    ):
        pytest.fail("The late journal transition must be reported")
    remaining = set(tmp_path.iterdir())
    wal = Path(f"{database}-wal")
    assert remaining == {database} or (
        not wal_creation_denied
        and remaining == {database, wal}
        and wal.stat().st_size == 0
    )
    assert remaining == files_on_failure
    assert database.read_bytes() == after_transition

    def connect_for_retry(database_uri: str, **kwargs):
        assert database_uri.endswith("&immutable=1")
        return connect(database_uri, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect_for_retry)
    with open_provider_sqlite(database, ProviderInputBudget()) as reader:
        assert reader.execute("SELECT payload FROM records").fetchall() == [("safe",)]
    assert set(tmp_path.iterdir()) == remaining
    assert not wal.exists() or wal.stat().st_size == 0
    assert database.read_bytes() == after_transition


@pytest.mark.parametrize("probe", ["header", "sidecar"])
def test_sqlite_setup_error_survives_failed_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe: str
) -> None:
    database = tmp_path / "source.sqlite"
    connect = sqlite3.connect
    with closing(connect(database)) as writer:
        writer.execute("CREATE TABLE records (payload TEXT)")
    original_error = sqlite3.OperationalError("unable to open database file")
    probe_attempted = False

    def refuse_probe(*args, **kwargs):
        nonlocal probe_attempted
        probe_attempted = True
        if probe == "sidecar":
            raise PermissionError("sidecar probe failed")
        raise OSError("header probe failed")

    class RefusedRead(sqlite3.Connection):
        def execute(self, sql, parameters=(), /):
            if sql == "SELECT 1 FROM sqlite_schema LIMIT 1":
                if probe == "sidecar":
                    monkeypatch.setattr(_shared, "provider_file_present", refuse_probe)
                else:
                    monkeypatch.setattr(_shared, "_sqlite_read_version", refuse_probe)
                raise original_error
            return super().execute(sql, parameters)

    def connect_with_failed_read(database_uri: str, **kwargs):
        return connect(database_uri, factory=RefusedRead, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect_with_failed_read)
    with (
        pytest.raises(sqlite3.OperationalError) as refused,
        open_provider_sqlite(database, ProviderInputBudget()),
    ):
        pytest.fail("SQLite failed to open the database")
    assert probe_attempted
    assert refused.value is original_error


@pytest.mark.parametrize("sidecar", ["none", "file", "directory"])
def test_sqlite_reports_late_sidecar_when_database_read_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sidecar: str
) -> None:
    database = tmp_path / "source.sqlite"
    wal = Path(f"{database}-wal")
    connect = sqlite3.connect
    with closing(connect(database)) as writer:
        writer.execute("CREATE TABLE records (payload TEXT)")

    class LateHeaderChange(sqlite3.Connection):
        def execute(self, sql, parameters=(), /):
            if sql == "BEGIN":
                with database.open("r+b") as handle:
                    handle.write(b"invalid database header")
                if sidecar == "file":
                    wal.touch()
                elif sidecar == "directory":
                    wal.mkdir()
            return super().execute(sql, parameters)

    def connect_with_header_change(database_uri: str, **kwargs):
        return connect(database_uri, factory=LateHeaderChange, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect_with_header_change)
    with (
        pytest.raises(sqlite3.DatabaseError) as refused,
        open_provider_sqlite(database, ProviderInputBudget()),
    ):
        pytest.fail("The invalid database must be refused")

    if sidecar == "none":
        assert refused.value.sqlite_errorcode == sqlite3.SQLITE_NOTADB
    else:
        assert isinstance(refused.value, ProviderSQLiteSourceError)
        assert str(refused.value) == "provider_sqlite_source_changed"
        assert wal.exists()


def test_sqlite_reads_zero_byte_database_without_sidecars(tmp_path: Path) -> None:
    database = tmp_path / "source.sqlite"
    database.touch()
    before_mtime = database.stat().st_mtime_ns
    with open_provider_sqlite(database, ProviderInputBudget()) as reader:
        assert reader.execute("SELECT name FROM sqlite_schema").fetchall() == []
    assert set(tmp_path.iterdir()) == {database}
    assert database.read_bytes() == b""
    assert database.stat().st_mtime_ns == before_mtime


@pytest.mark.parametrize("size", [20, 64, 99])
def test_sqlite_rejects_truncated_wal_database_before_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    database = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(database)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("CREATE TABLE records (payload TEXT)")
    header = database.read_bytes()[:size]
    assert header[18:20] == b"\x02\x02"
    database.write_bytes(header)
    before_mtime = database.stat().st_mtime_ns
    assert set(tmp_path.iterdir()) == {database}

    def unexpected_connect(*args, **kwargs):
        pytest.fail("SQLite must not open the truncated database")

    monkeypatch.setattr(sqlite3, "connect", unexpected_connect)
    with (
        pytest.raises(
            ProviderSQLiteSourceError, match=r"^provider_sqlite_invalid_header$"
        ),
        open_provider_sqlite(database, ProviderInputBudget()),
    ):
        pytest.fail("The truncated database must be refused")
    assert set(tmp_path.iterdir()) == {database}
    assert database.read_bytes() == header
    assert database.stat().st_mtime_ns == before_mtime


def test_sqlite_refuses_invalid_page_size_before_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("CREATE TABLE records (payload TEXT)")
    with database.open("r+b") as handle:
        handle.seek(16)
        handle.write(b"\x00\x00")

    def unexpected_connect(*args, **kwargs):
        pytest.fail("SQLite must not open a database with an invalid page size")

    monkeypatch.setattr(sqlite3, "connect", unexpected_connect)
    with (
        pytest.raises(
            ProviderSQLiteSourceError, match=r"^provider_sqlite_invalid_header$"
        ),
        open_provider_sqlite(database, ProviderInputBudget()),
    ):
        pytest.fail("The invalid page size must be refused")


@pytest.mark.parametrize(
    "header",
    [
        b"",
        b"SQLite format 3\0" + bytes(83),
        bytes(100),
        b"SQLite format 3\0\x10\x00\x03\x02" + bytes(80),
        b"SQLite format 3\0\x10\x00\x01\x03" + bytes(80),
    ],
)
@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
def test_sqlite_refuses_invalid_header_before_opening_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, header: bytes, suffix: str
) -> None:
    database = tmp_path / "source.sqlite"
    database.write_bytes(header)
    sidecar = Path(f"{database}{suffix}")
    sidecar.write_bytes(b"synthetic sidecar")

    def unexpected_connect(*args, **kwargs):
        pytest.fail("SQLite must not open an invalid header with a WAL or SHM")

    monkeypatch.setattr(sqlite3, "connect", unexpected_connect)
    with (
        pytest.raises(
            ProviderSQLiteSourceError, match=r"^provider_sqlite_invalid_header$"
        ),
        open_provider_sqlite(database, ProviderInputBudget()),
    ):
        pytest.fail("The incomplete database must be refused")
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == {
        database: header,
        sidecar: b"synthetic sidecar",
    }


@pytest.mark.parametrize(
    "layout",
    [
        "empty",
        "paired",
        "orphan",
        "orphan_after_connect",
        pytest.param("empty_mode_mismatch", marks=_unix_permissions),
        pytest.param("shm_mode_mismatch", marks=_unix_permissions),
    ],
)
def test_sqlite_checks_rollback_with_leftover_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    database = tmp_path / "source.sqlite"
    connect = sqlite3.connect
    with closing(connect(database)) as writer:
        writer.execute("CREATE TABLE records (payload TEXT)")
        writer.execute("INSERT INTO records VALUES ('safe')")
        writer.commit()
    assert database.read_bytes()[19] == 1
    wal = Path(f"{database}-wal")
    wal.write_bytes(
        b""
        if layout.startswith("empty") or layout == "orphan_after_connect"
        else b"stale"
    )
    shm = Path(f"{database}-shm")
    if layout == "paired":
        shm.write_bytes(bytes(32768))
    if layout in ("empty_mode_mismatch", "shm_mode_mismatch"):
        shm.touch()
        database.chmod(0o644)
        wal.chmod(0o600)
        shm.chmod(0o600)
    before = {path: _sqlite_file_state(path) for path in tmp_path.iterdir()}
    if layout in ("orphan", "orphan_after_connect", "shm_mode_mismatch"):

        def connect_with_wal_growth(database_uri: str, **kwargs):
            assert layout == "orphan_after_connect", "Unsafe sidecars reached SQLite"
            connection = connect(database_uri, **kwargs)
            wal.write_bytes(b"stale")
            before[wal] = _sqlite_file_state(wal)
            return connection

        monkeypatch.setattr(sqlite3, "connect", connect_with_wal_growth)
        code = (
            "provider_sqlite_wal_read_unavailable"
            if layout == "shm_mode_mismatch"
            else "provider_sqlite_wal_missing_shm"
        )
        with (
            pytest.raises(
                ProviderSQLiteSourceError,
                match=rf"^{code}$",
            ),
            open_provider_sqlite(database, ProviderInputBudget()),
        ):
            pytest.fail("SQLite cannot open a leftover WAL without a compatible SHM")
    else:
        with open_provider_sqlite(database, ProviderInputBudget()) as reader:
            assert reader.execute("SELECT payload FROM records").fetchall() == [
                ("safe",)
            ]
    assert {path: _sqlite_file_state(path) for path in tmp_path.iterdir()} == before


def test_sqlite_keeps_locking_for_memory_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("PRAGMA page_size=1024")
        writer.execute("PRAGMA cache_size=1")
        assert writer.execute("PRAGMA journal_mode=MEMORY").fetchone() == ("memory",)
        writer.execute("CREATE TABLE records (payload TEXT)")
        writer.executemany("INSERT INTO records VALUES (?)", [("a" * 800,)] * 10)
        writer.commit()
        # A small cache spills dirty pages to the database during the update.
        writer.execute("UPDATE records SET payload = ?", ("b" * 800,))
        assert set(tmp_path.iterdir()) == {database}

        connect = sqlite3.connect

        def no_wait(database_uri: str, **kwargs):
            return connect(database_uri, timeout=0, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", no_wait)
        with (
            pytest.raises(sqlite3.OperationalError, match="database is locked"),
            open_provider_sqlite(database, ProviderInputBudget()),
        ):
            pytest.fail("The rollback snapshot must respect the writer's lock")


def test_sqlite_rejects_wal_checkpoint_during_immutable_read(tmp_path: Path) -> None:
    database = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE records (payload TEXT)")
        writer.execute("INSERT INTO records VALUES ('before')")
        writer.commit()
    initial = database.stat()
    os.utime(database, ns=(initial.st_atime_ns, initial.st_mtime_ns - 10_000_000_000))

    with (
        pytest.raises(
            ProviderSQLiteSourceError, match=r"^provider_sqlite_source_changed$"
        ),
        open_provider_sqlite(database, ProviderInputBudget()) as reader,
    ):
        assert reader.execute("SELECT payload FROM records").fetchall() == [("before",)]
        with closing(sqlite3.connect(database)) as writer:
            writer.execute("UPDATE records SET payload = 'after'")
            writer.commit()
        assert set(tmp_path.iterdir()) == {database}
        assert database.stat().st_size == initial.st_size


def test_sqlite_budget_charges_sidecar_growth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "growing-wal.sqlite"
    writer = sqlite3.connect(database)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE records (payload TEXT)")
    writer.commit()
    wal = Path(f"{database}-wal")
    shm = Path(f"{database}-shm")
    total = database.stat().st_size + wal.stat().st_size + shm.stat().st_size
    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_SQLITE_BYTES", total + 1
    )
    with (
        pytest.raises(ProviderDataLimitError, match="provider_sqlite_file_too_large"),
        open_provider_sqlite(database, ProviderInputBudget()),
        wal.open("ab") as handle,
    ):
        handle.write(b"growth")
    writer.close()


def test_sqlite_budget_includes_live_rollback_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "journal.sqlite"
    writer = sqlite3.connect(database)
    writer.execute("CREATE TABLE records (payload TEXT)")
    writer.execute("INSERT INTO records VALUES ('before')")
    writer.commit()
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("UPDATE records SET payload = 'after'")
    journal = Path(f"{database}-journal")
    assert journal.is_file()
    total = database.stat().st_size + journal.stat().st_size
    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_SQLITE_BYTES", total - 1
    )
    with (
        pytest.raises(ProviderDataLimitError, match="provider_sqlite_file_too_large"),
        open_provider_sqlite(database, ProviderInputBudget()),
    ):
        pass
    writer.rollback()
    writer.close()


def test_sqlite_detects_symlink_substitution_during_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "source.sqlite"
    replacement = tmp_path / "private-canary.sqlite"
    for path in (database, replacement):
        connection = sqlite3.connect(path)
        connection.execute("CREATE TABLE records (payload TEXT)")
        connection.commit()
        connection.close()
    real_connect = sqlite3.connect

    def substitute(database_arg: str, *, uri: bool = False) -> sqlite3.Connection:
        original = tmp_path / "held.sqlite"
        database.rename(original)
        database.symlink_to(replacement)
        return real_connect(database_arg, uri=uri)

    monkeypatch.setattr("cli_consumption.adapters._shared.sqlite3.connect", substitute)
    with (
        pytest.raises(ProviderSQLiteSourceError) as error,
        open_provider_sqlite(database, ProviderInputBudget()),
    ):
        pass
    assert str(error.value) == "provider_sqlite_source_changed"
    assert "private-canary" not in str(error.value)


def test_provider_file_symlinks_are_rejected_without_exposing_the_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "private-canary.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "session.json"
    link.symlink_to(target)

    with pytest.raises(ProviderDataLimitError) as error:
        read_bounded_bytes(link)

    assert str(error.value) == "provider_file_symlink_not_allowed"
    assert "private-canary" not in str(error.value)


def test_open_descriptor_is_not_redirected_by_symlink_substitution(
    tmp_path: Path,
) -> None:
    path = tmp_path / "session.jsonl"
    replacement = tmp_path / "private-canary.jsonl"
    path.write_bytes(b"safe-1\nsafe-2\n")
    replacement.write_bytes(b"secret\n")
    lines = iter_bounded_jsonl_bytes(path)
    assert next(lines) == b"safe-1\n"
    original = tmp_path / "original.jsonl"
    path.rename(original)
    path.symlink_to(replacement)
    assert list(lines) == [b"safe-2\n"]


def test_snapshot_record_limit_is_enforced_while_adapters_build_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("cli_consumption.models.MAX_SNAPSHOT_RECORDS", 2)
    snapshot = Snapshot(provider="codex")

    snapshot.conversations.append({"id": "one"})
    snapshot.turns.append({"id": "two"})
    with pytest.raises(SnapshotValidationError, match="snapshot_too_large"):
        snapshot.model_calls.append({"id": "three"})


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("duplicate", [False, True])
def test_single_pass_selection_enforces_retained_record_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str, duplicate: bool
) -> None:
    from cli_consumption.adapters import claude, codex

    module = claude if provider == "claude" else codex
    adapter = claude.ClaudeAdapter() if provider == "claude" else codex.CodexAdapter()
    sources = []
    for index in range(3):
        home = tmp_path / str(index)
        session = "same" if duplicate else str(index)
        if provider == "claude":
            path = home / "projects" / "project" / "session.jsonl"
            events = [
                {"sessionId": session},
                {"type": "system", "subtype": "compact"},
            ]
        else:
            path = home / "sessions" / "session.jsonl"
            events = [
                {"type": "session_meta", "payload": {"id": session}},
                {"type": "compacted", "payload": {}},
            ]
        # A richer duplicate must replace its predecessor without double charging.
        events.extend({"ignored": "synthetic privacy canary"} for _ in range(index))
        path.parent.mkdir(parents=True)
        path.write_text("\n".join(json.dumps(event) for event in events))
        sources.append((str(index), home))

    monkeypatch.setattr("cli_consumption.models.MAX_SNAPSHOT_RECORDS", 3)
    original = module.iter_bounded_jsonl_bytes
    read_count = 0

    def counted(path, budget):
        nonlocal read_count
        read_count += 1
        yield from original(path, budget)

    monkeypatch.setattr(module, "iter_bounded_jsonl_bytes", counted)
    if duplicate:
        snapshot = adapter.collect(sources)
        assert snapshot.duplicate_conversations == 2
        assert snapshot.conversations[0]["source_machine"] == "2"
        assert "synthetic privacy canary" not in str(snapshot.to_dict())
        assert read_count == 3
    else:
        with pytest.raises(SnapshotValidationError, match="snapshot_too_large"):
            adapter.collect(sources)
        # Fail during construction, before reading another candidate or merging.
        assert read_count == 2
