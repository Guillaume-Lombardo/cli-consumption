"""Select duplicate conversation copies with exactly the storage rank.

Batched collection ingests copies of one conversation that fall in different
batches independently, so storage keeps the copy with the greatest stored rank
(:func:`cli_consumption.copy_rank.copy_rank`). An adapter whose in-memory
duplicate selection uses that same rank, and keeps the earlier copy on an exact
tie as storage keeps the stored one, therefore stores the same copy whatever the
batch boundaries.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from cli_consumption import models
from cli_consumption.copy_rank import ReadCandidateRank, snapshot_copy_rank
from cli_consumption.models import (
    _SNAPSHOT_COLLECTIONS,
    Snapshot,
    SnapshotValidationError,
)


@dataclass(slots=True)
class _Selected:
    rank: ReadCandidateRank
    fragment: Snapshot | None
    records: int


def _record_count(fragment: Snapshot) -> int:
    return sum(len(getattr(fragment, name)) for name in _SNAPSHOT_COLLECTIONS)


class CopySelector:
    """Keep the copy with the greatest storage rank for each external ID.

    Each offered copy is normalized into its own fragment containing one
    conversation and its child records. Malformed records of every copy count, as
    they do when the copies fall in different batches. Only selected fragments
    count toward the snapshot record limit, so a losing copy never spends it.
    """

    def __init__(self) -> None:
        self.duplicates = 0
        self.malformed = 0
        self._selected: dict[str, _Selected] = {}
        self._records = 0

    def offer(
        self,
        external_id: str,
        event_count: int,
        normalize: Callable[[], Snapshot],
    ) -> None:
        """Offer one copy; ``normalize`` builds its single-conversation fragment."""
        previous = self._selected.get(external_id)
        if previous is not None:
            self.duplicates += 1
        fragment: Snapshot | None
        try:
            fragment = normalize()
        except SnapshotValidationError as error:
            if error.code != "snapshot_too_large":
                raise
            # Only known to be too large: a greater event count can still discard
            # it, and an equal count keeps it so the merge enforces the limit.
            rank: ReadCandidateRank = (event_count, True)
            fragment = None
        else:
            if (
                len(fragment.conversations) != 1
                or fragment.conversations[0]["event_count"] != event_count
            ):
                raise ValueError("A copy fragment must hold one ranked conversation")
            self.malformed += fragment.malformed_records
            rank = (event_count, False, snapshot_copy_rank(fragment))
        if previous is not None and rank == previous.rank:
            self._fill_relationships(previous, fragment)
            return
        if previous is not None and rank < previous.rank:
            return
        records = _record_count(fragment) if fragment is not None else 0
        self._records += records - (previous.records if previous is not None else 0)
        if self._records > models.MAX_SNAPSHOT_RECORDS:
            raise SnapshotValidationError("snapshot_too_large")
        self._selected[external_id] = _Selected(rank, fragment, records)

    def _fill_relationships(
        self, previous: _Selected, fragment: Snapshot | None
    ) -> None:
        # Storage lets a copy with exactly the stored rank from the stored source
        # machine fill a missing child-owned relationship (ADR 0011), so an equal
        # copy from the selected copy's machine does the same here.
        if (
            previous.fragment is None
            or fragment is None
            or previous.fragment.subagents
            or not fragment.subagents
            or fragment.conversations[0].get("source_machine")
            != previous.fragment.conversations[0].get("source_machine")
        ):
            return
        self._records += len(fragment.subagents)
        if self._records > models.MAX_SNAPSHOT_RECORDS:
            raise SnapshotValidationError("snapshot_too_large")
        previous.fragment.subagents.extend(fragment.subagents)
        previous.records += len(fragment.subagents)

    def merge_into(self, snapshot: Snapshot) -> None:
        """Append every selected fragment in external-ID order."""
        snapshot.duplicate_conversations += self.duplicates
        snapshot.malformed_records += self.malformed
        for external_id in sorted(self._selected):
            fragment = self._selected[external_id].fragment
            if fragment is None:
                raise SnapshotValidationError("snapshot_too_large")
            for collection in _SNAPSHOT_COLLECTIONS:
                getattr(snapshot, collection).extend(getattr(fragment, collection))
