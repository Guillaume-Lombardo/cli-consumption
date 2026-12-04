from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import zlib
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from cli_consumption.models import (
    MAX_SNAPSHOT_RECORDS,
    Snapshot,
)
from cli_consumption.snapshot_split import split_partial_snapshot

FILE_MAGIC = b"CLI-CONSUMPTION-SNAPSHOT-V1\n"
SIGNATURE_SIZE = 64
MAX_SIGNED_FILE_BYTES = 64 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 256 * 1024 * 1024
MAX_KEY_BYTES = 64 * 1024
MAX_SNAPSHOTS = 64
# A file set packs batches so that even incompressible JSON stays inside the
# signed-file bound once compressed: deflate adds at most a few bytes per block.
MAX_PACKED_PAYLOAD_BYTES = MAX_SIGNED_FILE_BYTES - 1024 * 1024
PART_SUFFIX = ".part-"
MAX_SNAPSHOT_PARTS = 9_999
# Envelope version 2 binds each numbered part to its set, position, and end.
SET_FORMAT_VERSION = 2
_SET_ID = re.compile(r"[0-9a-f]{32}")
_PART_NAME = re.compile(re.escape(PART_SUFFIX) + r"([0-9]{4})\Z")

_SNAPSHOT_COLLECTIONS = (
    "conversations",
    "turns",
    "model_calls",
    "tool_calls",
    "work_items",
    "context_samples",
    "turn_settings",
    "compaction_events",
    "rate_limit_samples",
    "subagents",
    "git_commits",
)


class SnapshotFileError(ValueError):
    """A bounded snapshot-file failure safe for CLI output."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class SetPart:
    """The signed position of one file in a numbered snapshot file set."""

    set_id: str
    part: int
    final: bool


def write_snapshot_file(
    snapshots: list[Snapshot],
    output: Path,
    signing_key: Path,
    *,
    set_part: SetPart | None = None,
) -> None:
    """Validate, compress, sign, and atomically install an offline snapshot file."""
    if not snapshots or len(snapshots) > MAX_SNAPSHOTS:
        raise SnapshotFileError("snapshot_file_invalid")
    if set_part is None and _PART_NAME.search(output.name):
        # Ingestion reads a file at a part name only as a set member.
        raise SnapshotFileError("snapshot_file_invalid")
    validated = [Snapshot.from_dict(snapshot.to_dict()) for snapshot in snapshots]
    _bound_total_records(validated)
    envelope: dict[str, Any] = {
        "format": "cli-consumption.snapshot",
        "format_version": 1,
        "snapshots": [snapshot.to_dict() for snapshot in validated],
    }
    if set_part is not None:
        envelope["format_version"] = SET_FORMAT_VERSION
        envelope["set"] = {
            "id": set_part.set_id,
            "part": set_part.part,
            "final": set_part.final,
        }
    payload = _encoded(envelope)
    if len(payload) > MAX_DECOMPRESSED_BYTES:
        raise SnapshotFileError("snapshot_payload_too_large")
    compressed = gzip.compress(payload, compresslevel=9, mtime=0)
    private_key = _load_private_key(_read_regular_file(signing_key, MAX_KEY_BYTES))
    signed_content = FILE_MAGIC + compressed
    signature = private_key.sign(signed_content)
    if len(signature) != SIGNATURE_SIZE:
        raise SnapshotFileError("snapshot_key_invalid")
    contents = FILE_MAGIC + signature + compressed
    if len(contents) > MAX_SIGNED_FILE_BYTES:
        raise SnapshotFileError("snapshot_file_too_large")
    _atomic_write(output, contents)


class SnapshotFileSetWriter:
    """Pack a stream of snapshots into one signed file, or into numbered parts.

    Snapshots that fit one file's snapshot, record, and payload bounds are written
    to ``output`` exactly as ``write_snapshot_file`` would. A larger stream is
    written as ``<output>.part-0001`` onward. Each part is signed with a random set
    identifier, its position, and whether it ends the set, so ingestion refuses a
    missing, extra, or foreign part. A partial snapshot too large for one file is
    split at conversation boundaries. Parts are staged privately next to the output
    and installed only by ``finish``, which also removes the stale files of the
    other layout or of a longer earlier set. An interrupted installation can leave
    a mixed set, which ingestion refuses. ``abort`` leaves existing outputs
    untouched.
    """

    def __init__(self, output: Path, signing_key: Path) -> None:
        if _PART_NAME.search(output.name):
            # A part name is reserved for set members, which ``finish`` manages.
            raise SnapshotFileError("snapshot_file_invalid")
        self._output = output
        self._signing_key = signing_key
        self._set_id = secrets.token_hex(16)
        self._pending: list[Snapshot] = []
        self._pending_records = 0
        self._pending_bytes = 0
        self._parts: list[Path] = []
        self._staging: Path | None = None
        self.snapshots = 0

    def add(self, snapshot: Snapshot) -> None:
        validated = Snapshot.from_dict(snapshot.to_dict())
        # A single conversation above the packing bound is written alone, and the
        # file's own compressed and decompressed bounds decide whether it fits.
        pieces = split_partial_snapshot(
            validated,
            MAX_PACKED_PAYLOAD_BYTES,
            measure=lambda payload: len(_encoded(payload)),
            keep_oversized=True,
        )
        for piece in pieces:
            self._add_piece(piece)
        self.snapshots += len(pieces)

    def _add_piece(self, snapshot: Snapshot) -> None:
        records = _record_count(snapshot)
        size = _snapshot_size(snapshot)
        if self._pending and (
            len(self._pending) >= MAX_SNAPSHOTS
            or self._pending_records + records > MAX_SNAPSHOT_RECORDS
            or self._pending_bytes + size > MAX_PACKED_PAYLOAD_BYTES
        ):
            self._flush_part(final=False)
        self._pending.append(snapshot)
        self._pending_records += records
        self._pending_bytes += size

    def finish(self) -> int:
        """Install the file or parts and return how many files were written."""
        if not self._parts:
            write_snapshot_file(self._pending, self._output, self._signing_key)
            self._remove_stale_parts(first=1)
            return 1
        self._flush_part(final=True)
        targets = [self._part_path(n) for n in range(1, len(self._parts) + 1)]
        # A non-regular file at the base name would mask the set, and one at a
        # part name would stop installation half way: refuse both before any rename.
        for target in [self._output, *targets]:
            if os.path.lexists(target) and not stat.S_ISREG(
                target.stat(follow_symlinks=False).st_mode
            ):
                raise SnapshotFileError("snapshot_file_invalid")
        for staged, target in zip(self._parts, targets, strict=True):
            os.replace(staged, target)
        _fsync_directory(self._output.parent)
        self._remove_stale_file(self._output)
        self._remove_stale_parts(first=len(self._parts) + 1)
        self.abort()
        return len(self._parts)

    def abort(self) -> None:
        if self._staging is not None:
            shutil.rmtree(self._staging, ignore_errors=True)
            self._staging = None

    def _flush_part(self, *, final: bool) -> None:
        if len(self._parts) >= MAX_SNAPSHOT_PARTS:
            raise SnapshotFileError("snapshot_payload_too_large")
        if self._staging is None:
            self._output.parent.mkdir(parents=True, exist_ok=True)
            self._staging = Path(
                tempfile.mkdtemp(
                    prefix=f".{self._output.name}.", dir=self._output.parent
                )
            )
        number = len(self._parts) + 1
        path = self._staging / f"{number:04d}"
        write_snapshot_file(
            self._pending,
            path,
            self._signing_key,
            set_part=SetPart(self._set_id, number, final),
        )
        self._parts.append(path)
        self._pending = []
        self._pending_records = 0
        self._pending_bytes = 0

    def _part_path(self, number: int) -> Path:
        return part_path(self._output, number)

    def _remove_stale_parts(self, *, first: int) -> None:
        number = first
        while number <= MAX_SNAPSHOT_PARTS and self._remove_stale_file(
            self._part_path(number)
        ):
            number += 1

    @staticmethod
    def _remove_stale_file(path: Path) -> bool:
        try:
            current = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(current.st_mode):
            return False
        path.unlink()
        return True


def is_part_name(name: str) -> bool:
    """Return whether ``name`` is reserved for a member of a numbered set."""
    return _PART_NAME.search(name) is not None


def part_path(output: Path, number: int) -> Path:
    """Return the path of one numbered part of a snapshot file set."""
    return output.with_name(f"{output.name}{PART_SUFFIX}{number:04d}")


def snapshot_input_files(input_path: Path) -> list[Path]:
    """Return the file itself, or the contiguous parts written for that output."""
    if os.path.lexists(input_path):
        return [input_path]
    parts: list[Path] = []
    while len(parts) < MAX_SNAPSHOT_PARTS:
        candidate = part_path(input_path, len(parts) + 1)
        if not os.path.lexists(candidate):
            break
        parts.append(candidate)
    if not parts:
        raise SnapshotFileError("snapshot_file_invalid")
    return parts


def read_snapshot_file(input_path: Path, verification_key: Path) -> list[Snapshot]:
    """Verify an offline snapshot before bounded decompression and strict parsing."""
    return _read_snapshot_contents(input_path, verification_key)[0]


def verify_snapshot_inputs(paths: list[Path], verification_key: Path) -> list[str]:
    """Verify every file and every numbered set they form, keeping no snapshot.

    A file at a part name must be the signed part of that number, and a set member
    must stand at a part name. One base name holds one set and one set holds one
    base name, so parts cannot be swapped between sets, whether given by base name
    or one by one. Each set must be given whole: parts 1 to N of one set
    identifier, each once, with only part N marked final. Returns one content
    digest per path, which ``iter_verified_snapshots`` requires when the files are
    read again.
    """
    digests: list[str] = []
    sets: dict[str, list[SetPart]] = {}
    bases: dict[str, set[Path]] = {}
    sets_of_base: dict[Path, set[str]] = {}
    for path in paths:
        _, set_part, digest = _read_snapshot_contents(path, verification_key)
        digests.append(digest)
        name = _PART_NAME.search(path.name)
        if (name is None) != (set_part is None):
            raise SnapshotFileError("snapshot_file_invalid")
        if name is None or set_part is None:
            continue
        if int(name.group(1)) != set_part.part or name.start() == 0:
            raise SnapshotFileError("snapshot_file_invalid")
        # Aliases of one directory name the same base.
        base = path.parent.resolve() / path.name[: name.start()]
        sets.setdefault(set_part.set_id, []).append(set_part)
        bases.setdefault(set_part.set_id, set()).add(base)
        sets_of_base.setdefault(base, set()).add(set_part.set_id)
    if any(len(found) > 1 for found in [*bases.values(), *sets_of_base.values()]):
        raise SnapshotFileError("snapshot_file_invalid")
    for members in sets.values():
        numbers = sorted(member.part for member in members)
        finals = [member.part for member in members if member.final]
        if numbers != list(range(1, len(members) + 1)) or finals != [len(members)]:
            raise SnapshotFileError("snapshot_file_invalid")
    return digests


def iter_verified_snapshots(
    paths: list[Path], verification_key: Path, digests: list[str]
) -> Iterator[Snapshot]:
    """Read the files verified by ``verify_snapshot_inputs`` again, one at a time.

    A file whose content changed since verification is refused, so only verified
    bytes are ever ingested.
    """
    for path, digest in zip(paths, digests, strict=True):
        snapshots, _, current = _read_snapshot_contents(path, verification_key)
        if current != digest:
            raise SnapshotFileError("snapshot_file_invalid")
        yield from snapshots


def _read_snapshot_contents(
    input_path: Path, verification_key: Path
) -> tuple[list[Snapshot], SetPart | None, str]:
    contents = _read_regular_file(input_path, MAX_SIGNED_FILE_BYTES)
    if len(contents) <= len(FILE_MAGIC) + SIGNATURE_SIZE or not contents.startswith(
        FILE_MAGIC
    ):
        raise SnapshotFileError("snapshot_file_invalid")
    signature_start = len(FILE_MAGIC)
    signature_end = signature_start + SIGNATURE_SIZE
    signature = contents[signature_start:signature_end]
    compressed = contents[signature_end:]
    public_key = _load_public_key(_read_regular_file(verification_key, MAX_KEY_BYTES))
    try:
        public_key.verify(signature, FILE_MAGIC + compressed)
    except Exception as error:
        if error.__class__.__module__.startswith("cryptography"):
            raise SnapshotFileError("snapshot_signature_invalid") from None
        raise
    payload = _decompress_bounded(compressed)
    try:
        envelope = json.loads(payload, object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, SnapshotFileError):
        raise SnapshotFileError("snapshot_file_invalid") from None
    set_part = _set_part(envelope)
    if (
        envelope["format"] != "cli-consumption.snapshot"
        or not isinstance(envelope["snapshots"], list)
        or not 1 <= len(envelope["snapshots"]) <= MAX_SNAPSHOTS
    ):
        raise SnapshotFileError("snapshot_file_invalid")
    try:
        snapshots = [
            Snapshot.from_dict(value)
            for value in envelope["snapshots"]
            if isinstance(value, dict)
        ]
    except ValueError:
        raise SnapshotFileError("snapshot_file_invalid") from None
    if len(snapshots) != len(envelope["snapshots"]):
        raise SnapshotFileError("snapshot_file_invalid")
    _bound_total_records(snapshots)
    return snapshots, set_part, hashlib.sha256(contents).hexdigest()


def _set_part(envelope: object) -> SetPart | None:
    """Return the signed set position of a version-2 envelope, else ``None``."""
    base = {"format", "format_version", "snapshots"}
    if not isinstance(envelope, dict):
        raise SnapshotFileError("snapshot_file_invalid")
    version = envelope.get("format_version")
    if type(version) is int and version == 1 and set(envelope) == base:
        return None
    if not (
        type(version) is int
        and version == SET_FORMAT_VERSION
        and set(envelope) == {*base, "set"}
    ):
        raise SnapshotFileError("snapshot_file_invalid")
    position = envelope["set"]
    if not (
        isinstance(position, dict)
        and set(position) == {"id", "part", "final"}
        and isinstance(position["id"], str)
        and _SET_ID.fullmatch(position["id"])
        and type(position["part"]) is int
        and 1 <= position["part"] <= MAX_SNAPSHOT_PARTS
        and type(position["final"]) is bool
    ):
        raise SnapshotFileError("snapshot_file_invalid")
    return SetPart(position["id"], position["part"], position["final"])


def _load_private_key(data: bytes) -> Any:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
    except ModuleNotFoundError:
        raise SnapshotFileError("snapshot_dependency_missing") from None
    try:
        key = load_pem_private_key(data, password=None)
    except (TypeError, ValueError):
        raise SnapshotFileError("snapshot_key_invalid") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise SnapshotFileError("snapshot_key_invalid")
    return key


def _load_public_key(data: bytes) -> Any:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
    except ModuleNotFoundError:
        raise SnapshotFileError("snapshot_dependency_missing") from None
    try:
        key = load_pem_public_key(data)
    except ValueError:
        raise SnapshotFileError("snapshot_key_invalid") from None
    if not isinstance(key, Ed25519PublicKey):
        raise SnapshotFileError("snapshot_key_invalid")
    return key


def _read_regular_file(path: Path, limit: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
    except OSError:
        raise SnapshotFileError("snapshot_file_invalid") from None
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size > limit:
            code = (
                "snapshot_file_too_large"
                if file_stat.st_size > limit
                else "snapshot_file_invalid"
            )
            raise SnapshotFileError(code)
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            data = handle.read(limit + 1)
        if len(data) > limit:
            raise SnapshotFileError("snapshot_file_too_large")
        return data
    finally:
        os.close(descriptor)


def _decompress_bounded(compressed: bytes) -> bytes:
    try:
        with gzip.GzipFile(fileobj=BytesIO(compressed), mode="rb") as handle:
            payload = handle.read(MAX_DECOMPRESSED_BYTES + 1)
    except (EOFError, OSError, zlib.error):
        raise SnapshotFileError("snapshot_file_invalid") from None
    if len(payload) > MAX_DECOMPRESSED_BYTES:
        raise SnapshotFileError("snapshot_payload_too_large")
    return payload


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise SnapshotFileError("snapshot_file_invalid")
        result[key] = value
    return result


def _bound_total_records(snapshots: list[Snapshot]) -> None:
    if sum(_record_count(snapshot) for snapshot in snapshots) > MAX_SNAPSHOT_RECORDS:
        raise SnapshotFileError("snapshot_payload_too_large")


def _snapshot_size(snapshot: Snapshot) -> int:
    # Its encoded size plus the separating comma in the envelope array.
    return len(_encoded(snapshot.to_dict())) + 1


def _record_count(snapshot: Snapshot) -> int:
    return sum(
        len(getattr(snapshot, collection)) for collection in _SNAPSHOT_COLLECTIONS
    )


def _encoded(payload: object) -> bytes:
    # The same encoding as the file envelope, so packing bounds are exact.
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _atomic_write(output: Path, contents: bytes) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600
    try:
        current = output.stat(follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISREG(current.st_mode):
            mode = stat.S_IMODE(current.st_mode)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f".{output.name}.",
            suffix=".tmp",
            dir=output.parent,
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            os.chmod(temporary_path, mode)
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, output)
        _fsync_directory(output.parent)
    finally:
        if temporary_path is not None:
            with suppress(FileNotFoundError):
                temporary_path.unlink()


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        descriptor = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)
