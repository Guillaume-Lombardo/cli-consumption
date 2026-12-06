from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BufferedReader
from pathlib import Path
from typing import IO, Any

from cli_consumption.adapters._primitives import (
    MAX_BIGINT as MAX_BIGINT,
)
from cli_consumption.adapters._primitives import (
    SAFE_BASIC_LABEL as SAFE_BASIC_LABEL,
)
from cli_consumption.adapters._primitives import (
    basic_label as basic_label,
)
from cli_consumption.adapters._primitives import (
    counter as counter,
)
from cli_consumption.models import empty_tokens

MAX_PROVIDER_JSON_BYTES = 64 * 1024 * 1024
MAX_PROVIDER_JSONL_BYTES = 256 * 1024 * 1024
MAX_PROVIDER_JSONL_LINE_BYTES = 8 * 1024 * 1024
MAX_PROVIDER_CANDIDATES = 10_000
MAX_PROVIDER_READ_BYTES = 512 * 1024 * 1024
MAX_PROVIDER_SQLITE_BYTES = 512 * 1024 * 1024
MAX_PROVIDER_SQLITE_ROWS = 250_000
MAX_PROVIDER_SQLITE_FIELD_BYTES = 8 * 1024 * 1024
MAX_PROVIDER_SQLITE_FIELDS_BYTES = 256 * 1024 * 1024
SAFE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/+@-]*")
# IO_REPARSE_TAG_MOUNT_POINT is only exposed by stat on Windows.
_WINDOWS_JUNCTION_TAG = 0xA0000003


class ProviderDataLimitError(RuntimeError):
    """A privacy-safe failure raised when provider input exceeds a hard limit."""


class ProviderFileDisappearedError(ProviderDataLimitError):
    """The provider removed the path while its descriptor was being verified."""


class ProviderFileTypeError(ProviderDataLimitError):
    """A provider candidate is a symlink or another non-regular file."""


class ProviderSQLiteSourceError(sqlite3.OperationalError):
    """A provider database could not be read safely in its current state."""


class ProviderSQLiteInvalidHeaderError(ProviderSQLiteSourceError):
    """The database header could not be validated before opening SQLite."""

    def __init__(self, *, has_wal_sidecars: bool) -> None:
        super().__init__("provider_sqlite_invalid_header")
        self.has_wal_sidecars = has_wal_sidecars


class ProviderInputBudget:
    """Bound untrusted discovery and SQLite work across one collection."""

    def __init__(self, *, max_read_bytes: int | None = None) -> None:
        self._max_read_bytes = (
            MAX_PROVIDER_READ_BYTES if max_read_bytes is None else max_read_bytes
        )
        self.candidates = 0
        self.file_bytes = 0
        self.sqlite_file_bytes = 0
        self.sqlite_rows = 0
        self.sqlite_field_bytes = 0

    def sorted_paths(self, paths: Iterable[Path]) -> list[Path]:
        result: list[Path] = []
        for path in paths:
            self.item()
            result.append(path)
        return sorted(result)

    def candidate(self, path: Path) -> Path:
        self.item()
        return path

    def item(self) -> None:
        self.candidates += 1
        if self.candidates > MAX_PROVIDER_CANDIDATES:
            raise ProviderDataLimitError("provider_candidate_limit_exceeded")

    def file_data(self, size: int) -> None:
        self.file_bytes += size
        if self.file_bytes > self._max_read_bytes:
            raise ProviderDataLimitError("provider_read_limit_exceeded")

    def remaining_file_bytes(self) -> int:
        return max(0, self._max_read_bytes - self.file_bytes)

    def sqlite_files(self, size: int) -> None:
        self.sqlite_file_bytes += size
        if self.sqlite_file_bytes > MAX_PROVIDER_SQLITE_BYTES:
            raise ProviderDataLimitError("provider_sqlite_file_too_large")

    def rows(self, rows: Iterable[Any]) -> Iterator[Any]:
        for row in rows:
            self.sqlite_rows += 1
            if self.sqlite_rows > MAX_PROVIDER_SQLITE_ROWS:
                raise ProviderDataLimitError("provider_sqlite_row_limit_exceeded")
            yield row

    def json_field(self, value: Any) -> Any:
        if isinstance(value, str):
            if len(value) > MAX_PROVIDER_SQLITE_FIELD_BYTES:
                raise ProviderDataLimitError("provider_sqlite_field_too_large")
            size = len(value.encode("utf-8"))
        elif isinstance(value, bytes):
            size = len(value)
        else:
            return value
        if size > MAX_PROVIDER_SQLITE_FIELD_BYTES:
            raise ProviderDataLimitError("provider_sqlite_field_too_large")
        self.sqlite_field_bytes += size
        if self.sqlite_field_bytes > MAX_PROVIDER_SQLITE_FIELDS_BYTES:
            raise ProviderDataLimitError("provider_sqlite_fields_too_large")
        return value


def mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def list_value(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def label(value: object, maximum: int = 512) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if 0 < len(value) <= maximum and SAFE_LABEL.fullmatch(value) else None


def bounded_sum(*values: int) -> int:
    return min(MAX_BIGINT, sum(values))


def timestamp(value: object) -> datetime | None:
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, int | float) and math.isfinite(value):
            scale = 1000 if abs(value) > 10_000_000_000 else 1
            return datetime.fromtimestamp(value / scale, UTC)
        if isinstance(value, str) and value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return None
            return parsed.astimezone(UTC)
    except (OSError, OverflowError, ValueError):
        pass
    return None


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def tokens(
    *,
    uncached: object = 0,
    cached: object = 0,
    cache_write: object = 0,
    visible: object = 0,
    reasoning: object = 0,
    total: object = 0,
) -> dict[str, int]:
    remaining = MAX_BIGINT
    uncached_n = min(counter(uncached), remaining)
    remaining -= uncached_n
    cached_n = min(counter(cached), remaining)
    remaining -= cached_n
    write_n = min(counter(cache_write), remaining)
    remaining -= write_n
    visible_n = min(counter(visible), remaining)
    remaining -= visible_n
    reasoning_n = min(counter(reasoning), remaining)
    remaining -= reasoning_n
    input_n = uncached_n + cached_n + write_n
    output_n = visible_n + reasoning_n
    attributed = input_n + output_n
    unattributed_n = min(max(0, counter(total) - attributed), remaining)
    total_n = attributed + unattributed_n
    return {
        "input_tokens": input_n,
        "cached_input_tokens": cached_n,
        "cache_write_input_tokens": write_n,
        "output_tokens": output_n,
        "reasoning_output_tokens": reasoning_n,
        "total_tokens": total_n,
        "uncached_input_tokens": uncached_n,
        "visible_output_tokens": visible_n,
        "unattributed_tokens": unattributed_n,
    }


def add_tokens(target: dict[str, Any], value: dict[str, int]) -> None:
    remaining = MAX_BIGINT
    for field in (
        "uncached_input_tokens",
        "cached_input_tokens",
        "cache_write_input_tokens",
        "visible_output_tokens",
        "reasoning_output_tokens",
        "unattributed_tokens",
    ):
        amount = min(remaining, int(target[field]) + value[field])
        target[field] = amount
        remaining -= amount
    target["input_tokens"] = (
        target["uncached_input_tokens"]
        + target["cached_input_tokens"]
        + target["cache_write_input_tokens"]
    )
    target["output_tokens"] = (
        target["visible_output_tokens"] + target["reasoning_output_tokens"]
    )
    target["total_tokens"] = (
        target["input_tokens"] + target["output_tokens"] + target["unattributed_tokens"]
    )


def new_turn(
    conversation_id: str, external_id: str, started: datetime | None
) -> dict[str, Any]:
    return {
        "id": f"{conversation_id}:{external_id}",
        "conversation_id": conversation_id,
        "external_id": external_id,
        "started_at": iso(started),
        "ended_at": None,
        "status": "in-progress",
        "duration_ms": None,
        "time_to_first_token_ms": None,
        "model_calls": 0,
        "tool_calls": 0,
        **empty_tokens(),
    }


def finish_turn(
    turn: dict[str, Any], ended: datetime | None, status: str = "completed"
) -> None:
    turn["ended_at"] = turn["ended_at"] or iso(ended)
    start = timestamp(turn["started_at"])
    end = timestamp(turn["ended_at"])
    if start and end:
        turn["duration_ms"] = max(0, int((end - start).total_seconds() * 1000))
    turn["status"] = status


def project(directory: str | None, mappings: list[tuple[str, str]]) -> tuple[str, str]:
    if directory:
        normalized = directory.replace("\\", "/").rstrip("/")
        for name, prefix in sorted(
            mappings, key=lambda item: len(item[1]), reverse=True
        ):
            prefix = prefix.replace("\\", "/").rstrip("/")
            if normalized == prefix or normalized.startswith(prefix + "/"):
                return name, "mapping"
    return "outside-project", "none"


def digest_records(records: object) -> str:
    payload = json.dumps(records, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def read_json(path: Path, budget: ProviderInputBudget | None = None) -> object:
    return json.loads(read_bounded_bytes(path, budget))


def read_bounded_bytes(
    path: Path,
    budget: ProviderInputBudget | None = None,
    maximum: int = MAX_PROVIDER_JSON_BYTES,
    *,
    read_ahead: bool = True,
) -> bytes:
    active_budget = budget or ProviderInputBudget()
    size = min(maximum, active_budget.remaining_file_bytes()) + 1
    with _open_provider_file(path) as handle:
        if read_ahead:
            payload = handle.read(size)
            active_budget.file_data(len(payload))
        else:
            payload = b"".join(_read_prefix(handle, size, active_budget))
    if len(payload) > maximum:
        raise ProviderDataLimitError("provider_file_too_large")
    return payload


def _read_prefix(
    handle: BufferedReader, remaining: int, budget: ProviderInputBudget
) -> Iterator[bytes]:
    # read1 bounds each underlying read, including the final partial block.
    while remaining > 0:
        block = handle.read1(min(remaining, 64 * 1024))
        if not block:
            break
        budget.file_data(len(block))
        yield block
        remaining -= len(block)


def iter_bounded_prefix_bytes(
    path: Path, size: int, budget: ProviderInputBudget, *, maximum: int
) -> Iterator[bytes]:
    if size <= 0:
        return
    if size > maximum:
        raise ProviderDataLimitError("provider_file_too_large")
    if size > budget.remaining_file_bytes():
        raise ProviderDataLimitError("provider_read_limit_exceeded")
    with _open_provider_file(path) as handle:
        yield from _read_prefix(handle, size, budget)


def iter_bounded_jsonl_bytes(
    path: Path,
    budget: ProviderInputBudget | None = None,
    maximum_line: int = MAX_PROVIDER_JSONL_LINE_BYTES,
    maximum_file: int = MAX_PROVIDER_JSONL_BYTES,
    *,
    directory_fd: int | None = None,
) -> Iterator[bytes]:
    stream = (
        _open_provider_file(path)
        if directory_fd is None
        else _open_provider_file(path, directory_fd=directory_fd)
    )
    with stream as handle:
        yield from iter_bounded_jsonl_stream(
            handle, budget or ProviderInputBudget(), maximum_line, maximum_file
        )


def iter_bounded_jsonl_stream(
    handle: IO[bytes],
    budget: ProviderInputBudget,
    maximum_line: int = MAX_PROVIDER_JSONL_LINE_BYTES,
    maximum_file: int = MAX_PROVIDER_JSONL_BYTES,
    *,
    charge_reads: bool = True,
) -> Iterator[bytes]:
    total = 0
    while True:
        file_remaining = maximum_file - total
        limit = min(maximum_line, file_remaining)
        if charge_reads:
            limit = min(limit, budget.remaining_file_bytes())
        line = handle.readline(limit + 1)
        if not line:
            break
        total += len(line)
        if charge_reads:
            budget.file_data(len(line))
        if len(line) > file_remaining:
            raise ProviderDataLimitError("provider_file_too_large")
        if len(line) > maximum_line:
            raise ProviderDataLimitError("provider_line_too_large")
        yield line


def provider_file_present(path: Path) -> bool:
    """Distinguish a missing candidate from an entry the reader must validate."""
    try:
        path.lstat()
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return False
        raise
    return True


def glob_provider_files(root: Path, pattern: str) -> Iterator[Path]:
    """Include dangling file links even on Python versions that follow literal tails."""
    directory, _, filename = pattern.rpartition("/")
    if any(wildcard in filename for wildcard in "*?["):
        yield from root.glob(pattern)
        return
    for parent in root.glob(directory) if directory else (root,):
        path = parent / filename
        try:
            present = provider_file_present(path)
        except PermissionError:
            # Match pathlib's glob behavior for inaccessible candidates.
            continue
        if present:
            yield path


def _require_regular_file(metadata: os.stat_result) -> None:
    if stat.S_ISLNK(metadata.st_mode):
        raise ProviderFileTypeError("provider_file_symlink_not_allowed")
    if not stat.S_ISREG(metadata.st_mode):
        raise ProviderFileTypeError("provider_file_type_not_allowed")


def _open_provider_descriptor(path: Path, *, directory_fd: int | None = None) -> int:
    target = path.name if directory_fd is not None else path

    def stat_target() -> os.stat_result:
        if directory_fd is None:
            return path.stat(follow_symlinks=False)
        return os.stat(target, dir_fd=directory_fd, follow_symlinks=False)

    before = stat_target()
    _require_regular_file(before)
    nonblocking = getattr(os, "O_NONBLOCK", 0)
    flags = (
        os.O_RDONLY
        | nonblocking
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os.open(target, flags, dir_fd=directory_fd)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ProviderFileTypeError("provider_file_symlink_not_allowed") from None
        raise
    try:
        metadata = os.fstat(descriptor)
        _require_regular_file(metadata)
        identity = (metadata.st_dev, metadata.st_ino)
        if (before.st_dev, before.st_ino) != identity:
            raise ProviderDataLimitError("provider_file_source_changed")
        try:
            after = stat_target()
        except FileNotFoundError:
            raise ProviderFileDisappearedError("provider_file_source_changed") from None
        except OSError:
            raise ProviderDataLimitError("provider_file_source_changed") from None
        if (after.st_dev, after.st_ino) != identity:
            raise ProviderDataLimitError("provider_file_source_changed")
        if nonblocking:
            os.set_blocking(descriptor, True)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _open_provider_file(path: Path, *, directory_fd: int | None = None) -> Any:
    descriptor = (
        _open_provider_descriptor(path)
        if directory_fd is None
        else _open_provider_descriptor(path, directory_fd=directory_fd)
    )
    return os.fdopen(descriptor, "rb")


@contextmanager
def hold_provider_subdirectory(path: Path) -> Iterator[int | None]:
    """Pin one direct child of the resolved store while opening relative files."""
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or (
        getattr(metadata, "st_reparse_tag", 0) == _WINDOWS_JUNCTION_TAG
    ):
        raise ProviderFileTypeError("provider_directory_link_not_allowed")
    if os.stat not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        yield None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root = os.open(path.parent, flags)
    try:
        directory = os.open(path.name, flags, dir_fd=root)
        try:
            yield directory
        finally:
            os.close(directory)
    finally:
        os.close(root)


def provider_file_stamp(path: Path) -> tuple[int, int, int, int, int]:
    metadata = path.stat(follow_symlinks=False)
    _require_regular_file(metadata)
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


@dataclass(slots=True)
class _HeldSQLiteFile:
    path: Path
    descriptor: int
    device: int
    inode: int
    charged_size: int
    modified_ns: int
    changed_ns: int


def _hold_sqlite_file(path: Path) -> _HeldSQLiteFile:
    descriptor = _open_provider_descriptor(path)
    metadata = os.fstat(descriptor)
    return _HeldSQLiteFile(
        path,
        descriptor,
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _sqlite_paths(path: Path) -> tuple[Path, ...]:
    return (
        path,
        Path(f"{path}-wal"),
        Path(f"{path}-shm"),
        Path(f"{path}-journal"),
    )


def _sqlite_read_version(descriptor: int) -> int | None:
    """Return the read version, 0 for an empty file, or None for an invalid header."""
    os.lseek(descriptor, 0, os.SEEK_SET)
    header = os.read(descriptor, 100)
    encoded_page_size = int.from_bytes(header[16:18], "big")
    if (
        len(header) == 100
        and header.startswith(b"SQLite format 3\0")
        # A page size of 65536 uses the encoded value 1.
        and encoded_page_size in (1, 512, 1024, 2048, 4096, 8192, 16384, 32768)
        and header[18] in (1, 2)
        and header[19] in (1, 2)
    ):
        return header[19]
    return None if header else 0


def _require_sqlite_wal_shm(
    wal: _HeldSQLiteFile | None, shm: _HeldSQLiteFile | None
) -> None:
    # SQLite can create the SHM for an existing WAL even on a read-only open.
    if wal is not None and wal.charged_size and shm is None:
        raise ProviderSQLiteSourceError("provider_sqlite_wal_missing_shm")


def _sqlite_fchown_would_change(main: os.stat_result, sidecar: os.stat_result) -> bool:
    # A privileged fchown can clear these bits even with matching ownership.
    return bool(sidecar.st_mode & (stat.S_ISUID | stat.S_ISGID)) or (
        sidecar.st_uid,
        sidecar.st_gid,
    ) != (main.st_uid, main.st_gid)


def _sqlite_wal_metadata_would_change(
    database: _HeldSQLiteFile,
    wal: _HeldSQLiteFile | None,
    shm: _HeldSQLiteFile | None,
    *,
    is_wal: bool,
) -> bool:
    if os.name != "posix" or wal is None:
        return False
    wal_metadata = os.fstat(wal.descriptor)
    if not is_wal and wal_metadata.st_size == 0:
        # The Unix VFS treats an empty leftover WAL as absent in rollback mode.
        return False
    main = os.fstat(database.descriptor)
    mode = main.st_mode & 0o777
    root = os.geteuid() == 0
    # SQLite skips WAL fchown when the database's permission bits are zero.
    sidecars = [(wal_metadata, mode != 0)]
    if shm is not None:
        sidecars.append((os.fstat(shm.descriptor), True))
    for metadata, may_chown in sidecars:
        # The Unix VFS can normalize sidecar permissions even on a read-only open.
        if mode and metadata.st_size == 0 and (metadata.st_mode & 0o777) != mode:
            return True
        if root and may_chown and _sqlite_fchown_would_change(main, metadata):
            return True
    return False


def _sqlite_journal_metadata_would_change(
    database: _HeldSQLiteFile, journal: _HeldSQLiteFile | None
) -> bool:
    if os.name != "posix" or journal is None or os.geteuid() != 0:
        return False
    metadata = os.fstat(journal.descriptor)
    if metadata.st_size == 0:
        # The Unix VFS treats an empty journal as absent.
        return False
    main = os.fstat(database.descriptor)
    # Unix xOpen skips journal fchown when the database's permission mode is zero.
    return bool(main.st_mode & 0o777) and _sqlite_fchown_would_change(main, metadata)


@contextmanager
def open_provider_sqlite(
    path: Path, budget: ProviderInputBudget
) -> Iterator[sqlite3.Connection]:
    held: dict[Path, _HeldSQLiteFile] = {}
    connection: sqlite3.Connection | None = None
    verify_on_close = True
    try:
        sqlite_paths = _sqlite_paths(path)
        _, wal, shm, journal = sqlite_paths
        for candidate in sqlite_paths:
            if candidate != path and not provider_file_present(candidate):
                continue
            held[candidate] = _hold_sqlite_file(candidate)
        missing_wal_sidecars = tuple(
            sidecar for sidecar in (wal, shm) if sidecar not in held
        )
        budget.sqlite_files(sum(item.charged_size for item in held.values()))
        descriptor = held[path].descriptor
        read_version = _sqlite_read_version(descriptor)
        allow_empty = held[path].charged_size == 0 and len(held) == 1
        if read_version is None or (read_version == 0 and not allow_empty):
            raise ProviderSQLiteInvalidHeaderError(
                has_wal_sidecars=wal in held or shm in held
            )
        # SQLite uses the format read version at offset 19 to recognize WAL.
        is_wal = read_version == 2
        has_wal_pair = wal in held and shm in held
        immutable = read_version == 0 or (is_wal and not has_wal_pair)
        _require_sqlite_wal_shm(held.get(wal), held.get(shm))
        if not immutable and _sqlite_wal_metadata_would_change(
            held[path], held.get(wal), held.get(shm), is_wal=is_wal
        ):
            if not is_wal or held[wal].charged_size:
                raise ProviderSQLiteSourceError("provider_sqlite_wal_read_unavailable")
            immutable = True
        if (
            immutable
            and journal in held
            and (not is_wal or shm in held or held[journal].charged_size)
        ):
            # Immutable SQLite would also ignore a possible hot rollback journal.
            raise ProviderSQLiteSourceError("provider_sqlite_source_changed")
        if not immutable and _sqlite_journal_metadata_would_change(
            held[path], held.get(journal)
        ):
            raise ProviderSQLiteSourceError("provider_sqlite_journal_read_unavailable")
        uri = f"{path.absolute().as_uri()}?mode=ro"
        if immutable:
            uri += "&immutable=1"
        else:
            # SQLite may open a leftover WAL even if the header indicates rollback.
            uri += "&readonly_shm=1"
        try:
            connection = sqlite3.connect(uri, uri=True)
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.execute("PRAGMA query_only=ON")
            _verify_sqlite_files(path, held, budget, immutable=immutable)
            if _sqlite_read_version(descriptor) != read_version:
                raise ProviderSQLiteSourceError("provider_sqlite_source_changed")
            _require_sqlite_wal_shm(held.get(wal), held.get(shm))
            if not immutable and _sqlite_wal_metadata_would_change(
                held[path], held.get(wal), held.get(shm), is_wal=is_wal
            ):
                raise ProviderSQLiteSourceError("provider_sqlite_wal_read_unavailable")
            if not immutable and _sqlite_journal_metadata_would_change(
                held[path], held.get(journal)
            ):
                raise ProviderSQLiteSourceError(
                    "provider_sqlite_journal_read_unavailable"
                )
            connection.execute("BEGIN")
            # BEGIN is deferred. Check that the last writer has not removed
            # the sidecars before the schema read pins the snapshot.
            if (
                not immutable
                and has_wal_pair
                and not (provider_file_present(wal) and provider_file_present(shm))
            ):
                raise ProviderSQLiteSourceError("provider_sqlite_source_changed")
            connection.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
        except sqlite3.DatabaseError as error:
            if isinstance(error, ProviderSQLiteSourceError):
                raise
            try:
                late_source_change = any(
                    provider_file_present(sidecar) for sidecar in missing_wal_sidecars
                )
                if not late_source_change:
                    # Check for a version change even if SQLite could not create WAL.
                    failed_read_version = _sqlite_read_version(descriptor)
                    late_source_change = (
                        failed_read_version in (1, 2)
                        and failed_read_version != read_version
                    )
            except OSError:
                verify_on_close = False
                raise error from None
            if late_source_change:
                verify_on_close = False
                raise ProviderSQLiteSourceError(
                    "provider_sqlite_source_changed"
                ) from None
            if (
                isinstance(error, sqlite3.OperationalError)
                and not immutable
                and wal in held
            ):
                raise ProviderSQLiteSourceError(
                    "provider_sqlite_wal_read_unavailable"
                ) from None
            raise
        _verify_sqlite_files(path, held, budget, immutable=immutable)
        yield connection
    except sqlite3.DataError:
        raise ProviderDataLimitError("provider_sqlite_field_too_large") from None
    finally:
        try:
            # Setup may have already diagnosed a change or failed to inspect
            # the paths. Avoid masking that error during cleanup.
            if connection is not None and verify_on_close:
                _verify_sqlite_files(path, held, budget, immutable=immutable)
        finally:
            if connection is not None:
                connection.close()
            for item in held.values():
                os.close(item.descriptor)


def _verify_sqlite_files(
    path: Path,
    held: dict[Path, _HeldSQLiteFile],
    budget: ProviderInputBudget,
    *,
    immutable: bool,
) -> None:
    # A checkpoint can enlarge the database and remove its sidecars. Check
    # every held file's identity before charging growth.
    sizes: dict[Path, int] = {}
    for candidate, item in held.items():
        try:
            current = candidate.stat(follow_symlinks=False)
        except OSError:
            raise ProviderSQLiteSourceError("provider_sqlite_source_changed") from None
        if (current.st_dev, current.st_ino) != (item.device, item.inode):
            raise ProviderSQLiteSourceError("provider_sqlite_source_changed")
        # A checkpoint can remove its sidecars before verification. Same-size
        # changes within the filesystem's timestamp resolution can escape this check.
        if immutable and (
            current.st_size,
            current.st_mtime_ns,
            current.st_ctime_ns,
        ) != (
            item.charged_size,
            item.modified_ns,
            item.changed_ns,
        ):
            raise ProviderSQLiteSourceError("provider_sqlite_source_changed")
        sizes[candidate] = current.st_size
    for candidate in _sqlite_paths(path):
        item = held.get(candidate)
        if item is None:
            if candidate != path and provider_file_present(candidate):
                if immutable:
                    raise ProviderSQLiteSourceError("provider_sqlite_source_changed")
                item = _hold_sqlite_file(candidate)
                held[candidate] = item
                budget.sqlite_files(item.charged_size)
            continue
        size = sizes[candidate]
        if size > item.charged_size:
            budget.sqlite_files(size - item.charged_size)
            item.charged_size = size


def ensure_provider_sqlite_fields(
    connection: sqlite3.Connection,
    fields: Iterable[tuple[str, str]],
    *,
    where_equals: tuple[str, object] | None = None,
    not_indexed: bool = False,
) -> None:
    identifier = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
    # The equality filter comes first so SQLite skips other rows before it reads
    # and casts their payloads, even when the filter column is not indexed (SQLite
    # evaluates WHERE terms left to right on a full scan; keep this order).
    predicate = ""
    parameters: tuple[object, ...] = (MAX_PROVIDER_SQLITE_FIELD_BYTES,)
    if where_equals is not None:
        column, value = where_equals
        if not identifier.fullmatch(column):
            raise ValueError("invalid_sqlite_field_check")
        predicate = f'"{column}" = ? AND '
        parameters = (value, MAX_PROVIDER_SQLITE_FIELD_BYTES)
    scan = " NOT INDEXED" if not_indexed else ""
    for table, field in fields:
        if not identifier.fullmatch(table) or not identifier.fullmatch(field):
            raise ValueError("invalid_sqlite_field_check")
        oversized = connection.execute(
            f'SELECT 1 FROM "{table}"{scan} '
            f'WHERE {predicate}length(CAST("{field}" AS BLOB)) > ? LIMIT 1',
            parameters,
        ).fetchone()
        if oversized is not None:
            raise ProviderDataLimitError("provider_sqlite_field_too_large")


def sqlite_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row["name"]) for row in connection.execute(f'PRAGMA table_info("{table}")')
    }
