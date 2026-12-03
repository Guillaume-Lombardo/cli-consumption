"""Order normalized conversation copies using existing usage metadata."""

from collections.abc import Callable, Iterable, Mapping
from typing import Any, Concatenate, ParamSpec, Protocol, TypeVar

from cli_consumption.models import Snapshot, SnapshotValidationError
from cli_consumption.timestamps import canonical_timestamp

COPY_EVIDENCE_FIELDS = (
    "event_count",
    "ended_at",
    "model_calls",
    "tool_calls",
    "iterations",
    "compactions",
    "total_tokens",
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)


TURN_STATUS_RANK = {"in-progress": 1, "aborted": 2, "completed": 2}
CopyRank = tuple[tuple[Any, ...], int, str]
ReadCandidateRank = tuple[Any, ...]


def latest_turn_rank(turns: Iterable[Mapping[str, Any]]) -> int:
    """Rank the latest turn, preferring a terminal state at a shared start time."""
    return max(
        (
            (
                canonical_timestamp(turn["started_at"]) if turn["started_at"] else "",
                TURN_STATUS_RANK.get(turn["status"], 0),
            )
            for turn in turns
        ),
        default=("", 0),
    )[1]


def copy_rank(record: Mapping[str, Any], turn_rank: int = 0) -> CopyRank:
    """Prefer more events, then newer activity, then richer normalized usage."""
    ended_at = record["ended_at"]
    evidence = tuple(
        (canonical_timestamp(ended_at) if ended_at else "")
        if field == "ended_at"
        else record[field]
        for field in COPY_EVIDENCE_FIELDS
    )
    return (evidence, turn_rank, record["content_hash"])


def snapshot_copy_rank(snapshot: Snapshot) -> CopyRank:
    """Rank a normalized snapshot containing one conversation."""
    return copy_rank(snapshot.conversations[0], latest_turn_rank(snapshot.turns))


_NormalizeArgs = ParamSpec("_NormalizeArgs")


def rank_read_candidate(
    event_count: int,
    provider: str,
    normalize: Callable[Concatenate[Snapshot, _NormalizeArgs], None],
    *args: _NormalizeArgs.args,
    **kwargs: _NormalizeArgs.kwargs,
) -> ReadCandidateRank:
    """Rank a candidate and defer capacity errors until it is selected."""
    snapshot = Snapshot(provider=provider)
    try:
        normalize(snapshot, *args, **kwargs)
    except SnapshotValidationError as error:
        if error.code != "snapshot_too_large":
            raise
        # The candidate is only known to be too large. A greater event count can
        # discard it. At equal count keep it so actual collection enforces the limit.
        return (event_count, True)
    return (event_count, False, snapshot_copy_rank(snapshot))


class _CountedCopy(Protocol):
    @property
    def event_count(self) -> int: ...


_Copy = TypeVar("_Copy", bound=_CountedCopy)


def prefer_candidate(
    incoming: _Copy,
    previous: _Copy,
    normalize: Callable[[Snapshot, _Copy], None],
    provider: str,
) -> bool:
    """Normalize only when event counts are tied and compare the stored fields."""
    if incoming.event_count != previous.event_count:
        return incoming.event_count > previous.event_count
    new, old = Snapshot(provider=provider), Snapshot(provider=provider)
    normalize(new, incoming)
    normalize(old, previous)
    return snapshot_copy_rank(new) > snapshot_copy_rank(old)
