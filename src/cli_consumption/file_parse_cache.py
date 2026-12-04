"""Local memoization of normalized provider-file fragments."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import string
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from cli_consumption.adapters._shared import (
    ProviderDataLimitError,
    ProviderInputBudget,
    iter_bounded_prefix_bytes,
    provider_file_stamp,
)
from cli_consumption.models import (
    _SNAPSHOT_COLLECTIONS,
    CURRENT_SNAPSHOT_SCHEMA,
    Snapshot,
    SnapshotPayload,
    SnapshotValidationError,
)
from cli_consumption.schema import CURRENT_DATABASE_REVISION
from cli_consumption.storage import (
    FILE_CACHE_SALT_KEY,
    normalize_database_url,
    validate_snapshot_payload,
)

_MAX_ENTRY_BYTES = 8 * 1024 * 1024
_MAX_FRAGMENT_BYTES = 64 * 1024 * 1024
_MAX_CACHE_BYTES = 128 * 1024 * 1024
_MAX_CACHE_ENTRIES = 50_000
_ENCODE_CHUNK = 64 * 1024


@dataclass(frozen=True, slots=True)
class FileProbe:
    key: str
    stamp: tuple[int, int, int, int, int]
    provider: str
    machine: str


@dataclass(frozen=True, slots=True)
class FileFragment:
    snapshot: Snapshot
    read_malformed: int


def _encode_fragment(snapshot: Snapshot, read_malformed: int) -> bytes | None:
    document = {
        "snapshot": {
            "provider": snapshot.provider,
            "schema_version": snapshot.schema_version,
            "malformed_records": snapshot.malformed_records,
            "duplicate_conversations": snapshot.duplicate_conversations,
            **{name: getattr(snapshot, name) for name in _SNAPSHOT_COLLECTIONS},
        },
        "read_malformed": read_malformed,
    }
    compressor = zlib.compressobj(level=1)
    output = bytearray()
    buffer = bytearray()
    size = 0
    for chunk in json.JSONEncoder(separators=(",", ":")).iterencode(document):
        size += len(chunk)
        if size > _MAX_FRAGMENT_BYTES:
            return None
        buffer.extend(chunk.encode("ascii"))
        if len(buffer) >= _ENCODE_CHUNK:
            output.extend(compressor.compress(buffer))
            if len(output) > _MAX_ENTRY_BYTES:
                return None
            buffer.clear()
    output.extend(compressor.compress(buffer))
    output.extend(compressor.flush())
    return bytes(output) if len(output) <= _MAX_ENTRY_BYTES else None


class FileCache:
    def __init__(self, path: Path) -> None:
        self._uri = Path(os.path.abspath(path)).as_uri() + "?mode=rw"
        self._reader: sqlite3.Connection | None = None
        self._salt = secrets.token_hex(32)
        self._pending: dict[str, tuple[str, str, int, bytes]] = {}
        self._pending_bytes = 0
        self._hits: set[str] = set()

    @property
    def hits(self) -> int:
        return len(self._hits)

    @contextmanager
    def open(self) -> Iterator[FileCache]:
        try:
            self._reader = sqlite3.connect(
                self._uri.replace("?mode=rw", "?mode=ro"), uri=True, timeout=0.1
            )
            state = self._reader.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchall()
            if state == [(CURRENT_DATABASE_REVISION,)]:
                salt = self._reader.execute(
                    "SELECT digest FROM file_parse_cache "
                    "WHERE key = ? AND length(digest) = 64",
                    (FILE_CACHE_SALT_KEY,),
                ).fetchone()
                if (
                    salt
                    and isinstance(salt[0], str)
                    and len(salt[0]) == 64
                    and all(character in string.hexdigits for character in salt[0])
                ):
                    self._salt = salt[0]
                else:
                    self.close()
            else:
                self.close()
        except sqlite3.Error:
            self.close()
        try:
            yield self
        finally:
            self.close()

    def close(self) -> None:
        if self._reader is not None:
            self._reader.close()
            self._reader = None

    def _keyed_digest(self, *parts: object) -> str:
        value = json.dumps(parts, separators=(",", ":"), ensure_ascii=True)
        return hmac.digest(
            self._salt.encode("ascii"), value.encode("ascii"), "sha256"
        ).hex()

    def probe(
        self,
        provider: str,
        version: int,
        machine: str,
        path: Path,
        mappings: list[tuple[str, str]],
    ) -> FileProbe:
        key = self._keyed_digest(
            provider,
            version,
            CURRENT_SNAPSHOT_SCHEMA,
            CURRENT_DATABASE_REVISION,
            machine,
            os.path.abspath(path),
            mappings,
        )
        return FileProbe(key, provider_file_stamp(path), provider, machine)

    def lookup(
        self,
        probe: FileProbe,
        path: Path,
        budget: ProviderInputBudget,
        maximum: int,
        *,
        accept: Callable[[Snapshot], bool] | None = None,
        verified_read: tuple[str, int] | None = None,
    ) -> FileFragment | None:
        """Reuse metadata after verifying bytes here or in a multi-file reader."""
        if self._reader is None:
            return None
        stamp = self._keyed_digest(probe.stamp)
        try:
            row = self._reader.execute(
                "SELECT digest, read_bytes, payload FROM file_parse_cache "
                "WHERE key = ? AND stamp = ? AND length(payload) <= ? "
                "AND length(digest) = 64 AND typeof(read_bytes) = 'integer'",
                (probe.key, stamp, _MAX_ENTRY_BYTES),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        digest, read_bytes, payload = row
        size = probe.stamp[2]
        if (
            not isinstance(read_bytes, int)
            or not size <= read_bytes <= 2 * maximum
            or size > maximum
        ):
            return None
        # A matching cache candidate larger than the remaining raw-read budget
        # requires a split. Recheck the file with a fresh budget in its sub-batch.
        if verified_read is not None:
            verified_digest, verified_bytes = verified_read
            if (
                verified_bytes != read_bytes
                or self._keyed_digest(verified_digest) != digest
            ):
                return None
        elif size > budget.remaining_file_bytes():
            budget.file_data(size)
        try:
            decompressor = zlib.decompressobj()
            data = decompressor.decompress(payload, _MAX_FRAGMENT_BYTES + 1)
            if (
                len(data) > _MAX_FRAGMENT_BYTES
                or not decompressor.eof
                or decompressor.unused_data
            ):
                return None
            document = json.loads(data)
            result = validate_snapshot_payload(
                SnapshotPayload.model_validate(document["snapshot"])
            )
            read_malformed = document["read_malformed"]
        except (
            KeyError,
            SnapshotValidationError,
            ValueError,
            TypeError,
            OverflowError,
            RecursionError,
            zlib.error,
        ):
            return None
        if (
            len(result.conversations) != 1
            or result.subagents
            or result.provider != probe.provider
            or result.schema_version != CURRENT_SNAPSHOT_SCHEMA
            or result.conversations[0]["source_machine"] != probe.machine
            or not isinstance(read_malformed, int)
            or not 0 <= read_malformed <= read_bytes
            or (accept is not None and not accept(result))
        ):
            return None
        if verified_read is None:
            observed = hashlib.sha256()
            bytes_read = 0
            for block in iter_bounded_prefix_bytes(
                path, size, ProviderInputBudget(), maximum=maximum
            ):
                observed.update(block)
                bytes_read += len(block)
            if (
                bytes_read != size
                or provider_file_stamp(path) != probe.stamp
                or self._keyed_digest(observed.hexdigest()) != digest
            ):
                return None
            budget.file_data(read_bytes)
        self._hits.add(probe.key)
        return FileFragment(result, read_malformed)

    def remember(
        self,
        probe: FileProbe,
        path: Path,
        digest: str,
        read_bytes: int,
        snapshot: Snapshot,
        *,
        read_malformed: int,
    ) -> None:
        try:
            if provider_file_stamp(path) != probe.stamp:
                return
        except OSError:
            return
        except ProviderDataLimitError:
            return
        payload = _encode_fragment(snapshot, read_malformed)
        if payload is None:
            return
        previous = self._pending.pop(probe.key, None)
        if previous is not None:
            self._pending_bytes -= len(previous[3])
        if (
            self._pending_bytes + len(payload) > _MAX_CACHE_BYTES
            or len(self._pending) >= _MAX_CACHE_ENTRIES
        ):
            return
        self._pending[probe.key] = (
            self._keyed_digest(probe.stamp),
            self._keyed_digest(digest),
            read_bytes,
            payload,
        )
        self._pending_bytes += len(payload)

    def publish(self) -> None:
        """Write memoized candidates only after collection has succeeded."""
        if not self._pending:
            return
        self.close()
        with suppress(sqlite3.Error):
            connection = sqlite3.connect(self._uri, uri=True, timeout=0.1)
            try:
                with connection:
                    connection.execute(
                        "INSERT OR IGNORE INTO file_parse_cache "
                        "VALUES (?, '', ?, 0, X'')",
                        (FILE_CACHE_SALT_KEY, self._salt),
                    )
                    if connection.execute(
                        "SELECT digest FROM file_parse_cache WHERE key = ?",
                        (FILE_CACHE_SALT_KEY,),
                    ).fetchone() != (self._salt,):
                        return
                    connection.executemany(
                        "INSERT OR REPLACE INTO file_parse_cache "
                        "(key, stamp, digest, read_bytes, payload) "
                        "VALUES (?, ?, ?, ?, ?)",
                        ((key, *row) for key, row in self._pending.items()),
                    )
                    connection.execute(
                        "DELETE FROM file_parse_cache WHERE rowid IN ("
                        "SELECT rowid FROM (SELECT rowid, "
                        "sum(length(payload)) OVER (ORDER BY rowid DESC) AS bytes, "
                        "row_number() OVER (ORDER BY rowid DESC) AS entries "
                        "FROM file_parse_cache WHERE key <> ?) "
                        "WHERE bytes > ? OR entries > ?)",
                        (FILE_CACHE_SALT_KEY, _MAX_CACHE_BYTES, _MAX_CACHE_ENTRIES),
                    )
            finally:
                connection.close()


ACTIVE_FILE_CACHE: ContextVar[FileCache | None] = ContextVar(
    "active_file_cache", default=None
)
ACTIVE_NORMALIZATION_VERSION: ContextVar[int] = ContextVar(
    "active_normalization_version", default=1
)


@contextmanager
def local_file_cache(database: str, *, full: bool) -> Iterator[FileCache | None]:
    if full:
        yield None
        return
    try:
        url = make_url(normalize_database_url(database, create_parent=False))
    except ArgumentError:
        yield None
        return
    if (
        url.drivername not in {"sqlite", "sqlite+pysqlite"}
        or url.query
        or not url.database
        or url.database == ":memory:"
    ):
        yield None
        return

    with FileCache(Path(url.database)).open() as cache:
        token = ACTIVE_FILE_CACHE.set(cache)
        try:
            yield cache
        finally:
            ACTIVE_FILE_CACHE.reset(token)
