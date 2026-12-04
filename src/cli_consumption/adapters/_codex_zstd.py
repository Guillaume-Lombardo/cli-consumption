"""Bounded reading of the single Zstandard frame in a Codex rollout."""

from __future__ import annotations

import io
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    # This dependency is intentionally absent from the Python 3.14 environment.
    from backports import zstd  # ty: ignore[unresolved-import]

from cli_consumption.adapters._shared import (
    MAX_PROVIDER_JSONL_BYTES,
    ProviderDataLimitError,
    ProviderInputBudget,
    _open_provider_file,
    iter_bounded_jsonl_stream,
)

_CHUNK_BYTES = 64 * 1024
_MIN_EXPANSION_BYTES = 1024 * 1024
_MAX_EXPANSION_RATIO = 200
_MAX_WINDOW_LOG = 25  # 32 MiB
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


class InvalidCompressedRollout(ValueError):
    """A malformed or incomplete frame whose rollout must be discarded."""


class _RolloutReader(io.RawIOBase):
    def __init__(
        self,
        source: io.BufferedReader,
        budget: ProviderInputBudget,
        observe_raw: Callable[[bytes], None] | None = None,
    ) -> None:
        super().__init__()
        self._source = source
        self._budget = budget
        self._observe_raw = observe_raw
        self._compressed = 0
        self._decoded = 0
        self._source_size = os.fstat(source.fileno()).st_size
        if self._source_size > MAX_PROVIDER_JSONL_BYTES:
            raise ProviderDataLimitError("provider_file_too_large")
        self._decoder = zstd.ZstdDecompressor(
            options={zstd.DecompressionParameter.window_log_max: _MAX_WINDOW_LOG}
        )

    def readable(self) -> bool:
        return True

    def _read_compressed(self, maximum: int) -> bytes:
        remaining = MAX_PROVIDER_JSONL_BYTES - self._compressed
        data = self._source.read(
            min(maximum, remaining + 1, self._budget.remaining_file_bytes() + 1)
        )
        if len(data) > remaining:
            raise ProviderDataLimitError("provider_file_too_large")
        self._budget.file_data(len(data))
        self._compressed += len(data)
        if self._observe_raw is not None:
            self._observe_raw(data)
        return data

    def readinto(self, buffer, /) -> int:
        destination = memoryview(buffer)
        if not destination:
            return 0
        while not self._decoder.eof:
            data = b""
            if self._decoder.needs_input:
                first_chunk = self._compressed == 0
                data = self._read_compressed(_CHUNK_BYTES)
                if not data or (first_chunk and not data.startswith(_ZSTD_MAGIC)):
                    raise InvalidCompressedRollout("invalid_compressed_rollout")
            remaining = MAX_PROVIDER_JSONL_BYTES - self._decoded
            output = self._decoder.decompress(
                data,
                min(
                    len(destination),
                    _CHUNK_BYTES,
                    remaining + 1,
                    self._budget.remaining_file_bytes() + 1,
                ),
            )
            self._decoded += len(output)
            self._budget.file_data(len(output))
            if len(output) > remaining:
                raise ProviderDataLimitError("provider_file_too_large")
            if self._decoder.eof and (
                self._decoder.unused_data or self._read_compressed(1)
            ):
                raise InvalidCompressedRollout("invalid_compressed_rollout")
            compressed_size = (
                self._compressed if self._decoder.eof else self._source_size
            )
            if self._decoded > max(
                _MIN_EXPANSION_BYTES, _MAX_EXPANSION_RATIO * compressed_size
            ):
                raise ProviderDataLimitError("provider_decompression_ratio_exceeded")
            if output:
                destination[: len(output)] = output
                return len(output)
        return 0


def iter_rollout_zstd_lines(
    path: Path,
    budget: ProviderInputBudget,
    observe_raw: Callable[[bytes], None] | None = None,
) -> Iterator[bytes]:
    try:
        with (
            _open_provider_file(path) as source,
            io.BufferedReader(
                _RolloutReader(source, budget, observe_raw), _CHUNK_BYTES
            ) as stream,
        ):
            # The decoder accounts for output even when readline never yields it,
            # such as when a partially decoded line ends in a truncated frame.
            yield from iter_bounded_jsonl_stream(stream, budget, charge_reads=False)
    except zstd.ZstdError:
        raise InvalidCompressedRollout("invalid_compressed_rollout") from None
    except FileNotFoundError:
        raise FileNotFoundError("provider_rollout_read_failed") from None
    except OSError:
        raise OSError("provider_rollout_read_failed") from None
