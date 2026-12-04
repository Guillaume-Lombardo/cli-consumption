"""Split one partial batch into conversation-complete partial snapshots.

Provider-neutral git commit counters (ADR 0014) are split one commit at a time.

Shared by ``sync`` (request bound) and signed snapshot files (file bound). It needs
no optional dependency.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from cli_consumption.models import Snapshot, SnapshotValidationError

_CHILD_COLLECTIONS = (
    "turns",
    "model_calls",
    "tool_calls",
    "work_items",
    "context_samples",
    "turn_settings",
    "compaction_events",
    "rate_limit_samples",
)


_OPTIONAL_KEYS = ("rate_limit_samples", "git_commits")


def encoded_size(payload: object) -> int:
    """Return an upper bound of the compact JSON size of ``payload``.

    ASCII escaping is never shorter than UTF-8, so this bounds both the request
    encoding and the signed-file encoding; key order does not change the size.
    """
    return len(json.dumps(payload, separators=(",", ":"), allow_nan=False))


def split_partial_snapshot(
    snapshot: Snapshot,
    max_bytes: int,
    *,
    measure: Callable[[object], int] = encoded_size,
    keep_oversized: bool = False,
) -> list[Snapshot]:
    """Split one partial batch into conversation-complete parts of bounded size.

    A partial snapshot never replaces a scope-owned subagent graph (ADR 0012), so
    each conversation is ingested independently. Copies sharing an external ID stay
    together with every child record and the child-owned relationships that point
    at them, so each part is ingested exactly as the whole batch would be. Sizes are
    measured on the normalized payload with ``measure``, which should be the
    transport's own encoder. A complete snapshot, or one that already fits, is
    returned unchanged. Groups are packed with a conservative estimate, and every
    part is then measured exactly. A part still above the bound holds a single
    conversation group: it raises ``snapshot_too_large``, or with
    ``keep_oversized`` is returned alone for the caller to bound.
    """
    if not snapshot.partial:
        return [snapshot]
    snapshot = Snapshot.from_dict(snapshot.to_dict())
    if measure(snapshot.to_dict()) <= max_bytes:
        return [snapshot]
    groups: dict[str, dict[str, list[dict[str, Any]]]] = {}
    group_of_conversation: dict[str, str] = {}
    for conversation in snapshot.conversations:
        key = str(conversation["external_id"])
        group_of_conversation[str(conversation["id"])] = key
        groups.setdefault(key, {}).setdefault("conversations", []).append(conversation)
    unassigned: dict[str, list[dict[str, Any]]] = {}
    for name in _CHILD_COLLECTIONS:
        for record in getattr(snapshot, name):
            key = group_of_conversation.get(str(record["conversation_id"]))
            target = unassigned if key is None else groups[key]
            target.setdefault(name, []).append(record)
    for edge in snapshot.subagents:
        target = groups.get(str(edge["child_thread_id"]), unassigned)
        target.setdefault("subagents", []).append(edge)
    # Git commits are independent of conversations: each one is its own group.
    for index, commit in enumerate(snapshot.git_commits):
        groups[f"\0git\0{index}"] = {"git_commits": [commit]}

    # The largest envelope any part can have: the counters go on the first part.
    envelope = measure(_part(snapshot, {}, first=True).to_dict())
    # Optional collections are omitted when empty, so their key is not in the
    # envelope above: charge it for every one this snapshot carries.
    envelope += sum(
        measure({name: []}) for name in _OPTIONAL_KEYS if getattr(snapshot, name)
    )
    budget = max_bytes - envelope
    parts: list[dict[str, list[dict[str, Any]]]] = [unassigned]
    used = _group_size(unassigned, measure)
    for group in groups.values():
        size = _group_size(group, measure)
        # A group above the budget is never packed with another one.
        if used and used + size > budget:
            parts.append({})
            used = 0
        for name, records in group.items():
            parts[-1].setdefault(name, []).extend(records)
        used += size
    pieces = [
        _part(snapshot, part, first=index == 0) for index, part in enumerate(parts)
    ]
    if not keep_oversized and any(
        measure(piece.to_dict()) > max_bytes for piece in pieces
    ):
        raise SnapshotValidationError("snapshot_too_large")
    return pieces


def _part(
    snapshot: Snapshot, records: dict[str, list[dict[str, Any]]], *, first: bool
) -> Snapshot:
    piece = Snapshot(
        provider=snapshot.provider,
        malformed_records=snapshot.malformed_records if first else 0,
        duplicate_conversations=snapshot.duplicate_conversations if first else 0,
        partial=True,
    )
    for name, values in records.items():
        getattr(piece, name).extend(values)
    return piece


def _group_size(
    group: dict[str, list[dict[str, Any]]], measure: Callable[[object], int]
) -> int:
    # Each record also costs at most one separating comma in its collection array.
    return sum(measure(record) + 1 for records in group.values() for record in records)
