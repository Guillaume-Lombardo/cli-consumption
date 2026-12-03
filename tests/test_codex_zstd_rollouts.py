from __future__ import annotations

import json
import os
from hashlib import shake_256
from pathlib import Path

import pytest
from click.utils import strip_ansi
from typer.testing import CliRunner

from cli_consumption.adapters import _codex_zstd, _shared, codex
from cli_consumption.adapters._codex_zstd import (
    InvalidCompressedRollout,
    iter_rollout_zstd_lines,
    zstd,
)
from cli_consumption.adapters._shared import ProviderDataLimitError, ProviderInputBudget
from cli_consumption.adapters.codex import CodexAdapter
from cli_consumption.cli import app

CANARY = "COMPRESSED_PRIVATE_CANARY"
META = b'{"type":"session_meta","payload":{"id":"recoverable"}}\n'


@pytest.mark.parametrize("damage", ["magic", "checksum", "truncated", "trailing"])
def test_invalid_frame_is_discarded_and_reported_without_sensitive_details(
    tmp_path: Path, damage: str
) -> None:
    root = tmp_path / CANARY
    sessions = root / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "good.jsonl").write_bytes(META)
    records = META.replace(b"recoverable", b"discarded") + (
        json.dumps({"type": "response_item", "payload": {"text": CANARY}}).encode()
        + b"\n"
    )
    frame = zstd.compress(records, options={zstd.CompressionParameter.checksum_flag: 1})
    damaged = {
        "magic": CANARY.encode(),
        "checksum": frame[:-1] + bytes([frame[-1] ^ 1]),
        "truncated": frame[:-1],
        "trailing": frame + CANARY.encode(),
    }[damage]
    (sessions / f"{CANARY}.jsonl.zst").write_bytes(damaged)

    adapter = CodexAdapter()
    sources = [("test", root)]
    snapshots = [
        adapter.collect(sources),
        *(batch.snapshot for batch in adapter.collect_incrementally(sources)),
    ]
    for snapshot in snapshots:
        assert snapshot.malformed_records == 1
        assert [row["id"] for row in snapshot.conversations] == ["codex:recoverable"]
        assert CANARY not in str(snapshot.to_dict())

    result = CliRunner().invoke(
        app,
        [
            "collect",
            "--source",
            f"test={root}",
            "--provider",
            "codex",
            "--database",
            str(tmp_path / "refused.sqlite"),
            "--strict",
            "--json",
        ],
    )
    assert result.exit_code == 2
    output = strip_ansi(result.output)
    assert "--strict refused" in output
    assert CANARY not in output


def test_malformed_json_in_a_valid_frame_uses_normal_rollout_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "rollout.jsonl.zst").write_bytes(
        zstd.compress(META + CANARY.encode() + b"\n[]")
    )
    # Exercise lines split over decoder reads and an unterminated final line.
    monkeypatch.setattr(_codex_zstd, "_CHUNK_BYTES", 13)
    snapshot = CodexAdapter().collect([("test", tmp_path)])
    assert snapshot.malformed_records == 2
    assert len(snapshot.conversations) == 1
    assert CANARY not in str(snapshot.to_dict())


@pytest.mark.parametrize(
    ("limit", "code"),
    [
        ("file", "provider_file_too_large"),
        ("line", "provider_line_too_large"),
        ("ratio", "provider_decompression_ratio_exceeded"),
        ("compressed", "provider_file_too_large"),
        ("aggregate", "provider_read_limit_exceeded"),
    ],
)
def test_compressed_rollout_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, code: str
) -> None:
    path = tmp_path / f"{CANARY}.jsonl.zst"
    data = b"{}\n" * 500
    if limit == "ratio":
        data *= 1_000  # Well under file and line caps, but expands past 200:1.
    frame = zstd.compress(data)
    path.write_bytes(frame)
    if limit in {"file", "line"}:
        read_lines = _shared.iter_bounded_jsonl_stream
        limits = {"maximum_file": 100} if limit == "file" else {"maximum_line": 2}

        def bounded_lines(handle, budget, *, charge_reads):
            return read_lines(handle, budget, charge_reads=charge_reads, **limits)

        monkeypatch.setattr(_codex_zstd, "iter_bounded_jsonl_stream", bounded_lines)
    elif limit == "compressed":
        monkeypatch.setattr(_codex_zstd, "MAX_PROVIDER_JSONL_BYTES", len(frame) - 1)
    elif limit == "aggregate":
        monkeypatch.setattr(_shared, "MAX_PROVIDER_READ_BYTES", len(data))

    with pytest.raises(ProviderDataLimitError, match=f"^{code}$"):
        list(iter_rollout_zstd_lines(path, ProviderInputBudget()))


def test_truncated_frame_output_still_counts_toward_collection_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "truncated.jsonl.zst"
    frame = zstd.compress(
        b"a" * 900_000, options={zstd.CompressionParameter.checksum_flag: 1}
    )
    path.write_bytes(frame[:-1])
    monkeypatch.setattr(_shared, "MAX_PROVIDER_READ_BYTES", 950_000)
    budget = ProviderInputBudget()

    with pytest.raises(InvalidCompressedRollout):
        list(iter_rollout_zstd_lines(path, budget))
    with pytest.raises(ProviderDataLimitError, match="provider_read_limit_exceeded"):
        list(iter_rollout_zstd_lines(path, budget))


def test_ratio_limit_allows_a_compressible_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rollout.jsonl.zst"
    data = b"a" * 1_300_000 + b"\n" + shake_256(b"synthetic tail").digest(20_000)
    frame = zstd.compress(data)
    path.write_bytes(frame)
    monkeypatch.setattr(_codex_zstd, "_CHUNK_BYTES", 1_024)

    assert b"".join(iter_rollout_zstd_lines(path, ProviderInputBudget())) == data


@pytest.mark.parametrize("incremental", [False, True])
@pytest.mark.parametrize("stat_call", [1, 2], ids=["before-open", "after-open"])
@pytest.mark.parametrize("prelisted", [False, True])
def test_live_compression_while_opening_a_discovered_rollout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    incremental: bool,
    stat_call: int,
    prelisted: bool,
) -> None:
    path = tmp_path / "sessions" / "rollout.jsonl"
    path.parent.mkdir()
    path.write_bytes(META)
    compressed_path = path.with_suffix(".jsonl.zst")
    if prelisted:
        compressed_path.write_bytes(zstd.compress(META))
    stat = Path.stat
    stats = 0

    def replace_at_stat(candidate, *args, **kwargs):
        nonlocal stats
        if candidate == path:
            stats += 1
            if stats == stat_call:
                if not prelisted:
                    compressed_path.write_bytes(zstd.compress(META))
                path.unlink()
        return stat(candidate, *args, **kwargs)

    read_compressed = codex.iter_rollout_zstd_lines
    reads = 0

    def count_compressed_reads(candidate, budget):
        nonlocal reads
        reads += 1
        yield from read_compressed(candidate, budget)

    monkeypatch.setattr(Path, "stat", replace_at_stat)
    monkeypatch.setattr(codex, "iter_rollout_zstd_lines", count_compressed_reads)
    monkeypatch.setattr(codex, "INCREMENTAL_CANDIDATES_PER_BATCH", 1)
    adapter = CodexAdapter()
    sources = [("test", tmp_path)]
    if incremental:
        snapshots = [batch.snapshot for batch in adapter.collect_incrementally(sources)]
    else:
        snapshots = [adapter.collect(sources)]

    assert reads == 1
    assert sum(snapshot.duplicate_conversations for snapshot in snapshots) == 0
    assert [row["id"] for snapshot in snapshots for row in snapshot.conversations] == [
        "codex:recoverable"
    ]


@pytest.mark.parametrize("vanishes_after_open", [False, True])
def test_rollout_identity_change_is_refused_even_with_a_compressed_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vanishes_after_open: bool
) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    path = sessions / "rollout.jsonl"
    path.write_bytes(META)
    path.with_suffix(".jsonl.zst").write_bytes(zstd.compress(META))
    replacement = tmp_path / "replacement"
    replacement.write_bytes(META)
    open_file = os.open
    stat = Path.stat
    stats = 0

    def open_replacement(candidate, *args, **kwargs):
        if candidate == path:
            replacement.replace(path)
            descriptor = open_file(candidate, *args, **kwargs)
            path.unlink()
            return descriptor
        return open_file(candidate, *args, **kwargs)

    def replace_at_stat(candidate, *args, **kwargs):
        nonlocal stats
        if candidate == path:
            stats += 1
            if stats == 2:
                replacement.replace(path)
        return stat(candidate, *args, **kwargs)

    if vanishes_after_open:
        monkeypatch.setattr(os, "open", open_replacement)
    else:
        monkeypatch.setattr(Path, "stat", replace_at_stat)

    with pytest.raises(ProviderDataLimitError, match=r"^provider_file_source_changed$"):
        CodexAdapter().collect([("test", tmp_path)])


def test_a_symlinked_compressed_rollout_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "source.zst"
    source.write_bytes(zstd.compress(META))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / f"{CANARY}.jsonl.zst").symlink_to(source)

    adapter = CodexAdapter()
    sources = [("test", tmp_path)]
    code = r"^provider_file_symlink_not_allowed$"
    with pytest.raises(ProviderDataLimitError, match=code):
        adapter.collect(sources)
    with pytest.raises(ProviderDataLimitError, match=code):
        list(adapter.collect_incrementally(sources))
