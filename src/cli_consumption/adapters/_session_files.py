"""Shared collection for independent, single-file conversation candidates."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypeVar

from cli_consumption.adapters._shared import ProviderFileTypeError, ProviderInputBudget
from cli_consumption.copy_rank import snapshot_copy_rank
from cli_consumption.file_parse_cache import (
    ACTIVE_FILE_CACHE,
    ACTIVE_NORMALIZATION_VERSION,
)
from cli_consumption.models import _SNAPSHOT_COLLECTIONS, Snapshot


class _Source(Protocol):
    @property
    def external_id(self) -> str: ...

    @property
    def event_count(self) -> int: ...

    @property
    def digest(self) -> str: ...


_SourceT = TypeVar("_SourceT", bound=_Source)


@dataclass(slots=True)
class _Candidate:
    event_count: int
    normalize: Callable[[], Snapshot]


def collect_session_files(
    provider: str,
    paths: Iterable[tuple[str, Path]],
    mappings: list[tuple[str, str]],
    budget: ProviderInputBudget,
    maximum: int,
    read: Callable[[Path, str, ProviderInputBudget], tuple[_SourceT | None, int]],
    normalize: Callable[[Snapshot, _SourceT, list[tuple[str, str]]], None],
) -> Snapshot:
    cache = ACTIVE_FILE_CACHE.get()
    version = ACTIVE_NORMALIZATION_VERSION.get()
    selected: dict[str, _Candidate] = {}
    duplicates = malformed = 0

    def load(machine: str, path: Path) -> tuple[str | None, _Candidate | None, int]:
        probe = (
            cache.probe(provider, version, machine, path, mappings) if cache else None
        )
        hit = cache.lookup(probe, path, budget, maximum) if cache and probe else None
        if hit is not None:
            record = hit.snapshot.conversations[0]
            return (
                record["external_id"],
                _Candidate(record["event_count"], lambda: hit.snapshot),
                hit.read_malformed,
            )
        before = budget.file_bytes
        source, invalid = read(path, machine, budget)
        if source is None:
            return None, None, invalid
        read_cost = budget.file_bytes - before

        def materialize() -> Snapshot:
            snapshot = Snapshot(provider=provider)
            normalize(snapshot, source, mappings)
            if cache is not None and probe is not None:
                cache.remember(
                    probe,
                    path,
                    source.digest,
                    read_cost,
                    snapshot,
                    read_malformed=invalid,
                )
            return snapshot

        return source.external_id, _Candidate(source.event_count, materialize), invalid

    for machine, path in paths:
        try:
            identifier, candidate, invalid = load(machine, path)
        except ProviderFileTypeError:
            malformed += 1
            continue
        malformed += invalid
        if identifier is None or candidate is None:
            continue
        previous = selected.get(identifier)
        if previous is not None:
            duplicates += 1
            if candidate.event_count < previous.event_count or (
                candidate.event_count == previous.event_count
                and snapshot_copy_rank(candidate.normalize())
                <= snapshot_copy_rank(previous.normalize())
            ):
                continue
        selected[identifier] = candidate

    snapshot = Snapshot(
        provider=provider,
        malformed_records=malformed,
        duplicate_conversations=duplicates,
    )
    for identifier in sorted(selected):
        fragment = selected[identifier].normalize()
        snapshot.malformed_records += fragment.malformed_records
        for collection in _SNAPSHOT_COLLECTIONS:
            getattr(snapshot, collection).extend(getattr(fragment, collection))
    return snapshot
