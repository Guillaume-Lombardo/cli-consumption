"""Split one partial batch into conversation-complete partial snapshots.

Shared by ``sync`` (request bound) and signed snapshot files (file bound). It needs
no optional dependency.
"""

from __future__ import annotations

import json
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
)


def encoded_size(payload: object) -> int:
    """Return an upper bound of the compact JSON size of ``payload``.

    ASCII escaping is never shorter than UTF-8, so this bounds both the request
    encoding and the signed-file encoding; key order does not change the size.
    """
    return len(json.dumps(payload, separators=(",", ":"), allow_nan=False))


def split_partial_snapshot(snapshot: Snapshot, max_bytes: int) -> list[Snapshot]:
    """Split one partial batch into conversation-complete parts of bounded size.

    A partial snapshot never replaces a scope-owned subagent graph (ADR 0012), so
    each conversation is ingested independently. Copies sharing an external ID stay
    together with every child record and the child-owned relationships that point
    at them, so each part is ingested exactly as the whole batch would be. Sizes are
    measured on the normalized payload that is actually encoded. A complete
    snapshot, or one that already fits, is returned unchanged; a single
    conversation group above the bound raises ``snapshot_too_large``.
    """
    if not snapshot.partial:
        return [snapshot]
    snapshot = Snapshot.from_dict(snapshot.to_dict())
    if encoded_size(snapshot.to_dict()) <= max_bytes:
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

    # The largest envelope any part can have: the counters go on the first part.
    envelope = encoded_size(_part(snapshot, {}, first=True).to_dict())
    budget = max_bytes - envelope
    parts: list[dict[str, list[dict[str, Any]]]] = [unassigned]
    used = _group_size(unassigned)
    if used > budget:
        raise SnapshotValidationError("snapshot_too_large")
    for group in groups.values():
        size = _group_size(group)
        if size > budget:
            raise SnapshotValidationError("snapshot_too_large")
        if used and used + size > budget:
            parts.append({})
            used = 0
        for name, records in group.items():
            parts[-1].setdefault(name, []).extend(records)
        used += size
    return [_part(snapshot, part, first=index == 0) for index, part in enumerate(parts)]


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


def _group_size(group: dict[str, list[dict[str, Any]]]) -> int:
    # Each record also costs one separating comma in its collection array.
    return sum(
        encoded_size(record) + 1 for records in group.values() for record in records
    )
