from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator
from itertools import chain
from pathlib import Path
from typing import Any

from cli_consumption.adapters._copy_selection import CopySelector
from cli_consumption.adapters._incremental import (
    INCREMENTAL_CANDIDATES_PER_BATCH,
    bounded_sorted_paths,
    charge_candidates,
    iter_source_batches,
)
from cli_consumption.adapters._kimi_code import offer_kimi_code_session
from cli_consumption.adapters._shared import (
    ProviderFileTypeError,
    ProviderInputBudget,
    add_tokens,
    digest_records,
    finish_turn,
    glob_provider_files,
    iso,
    iter_bounded_jsonl_bytes,
    label,
    mapping,
    new_turn,
    timestamp,
    tokens,
)
from cli_consumption.adapters.base import CollectionBatch
from cli_consumption.models import Snapshot, empty_tokens

_Item = tuple[str, Path]


def _session_items(
    home: Path, sort: Callable[[Iterable[Path]], list[Path]]
) -> list[_Item]:
    """List legacy wire logs, then Kimi Code session states, of one home."""
    sessions = home / "sessions"
    wires = sort(glob_provider_files(sessions, "*/*/wire.jsonl"))
    # Kimi Code names its own sessions session_*, and imported sessions ses_*.
    states = sort(
        chain(
            glob_provider_files(sessions, "*/session_*/state.json"),
            glob_provider_files(sessions, "*/ses_*/state.json"),
        )
    )
    if not wires and not states:
        raise ValueError(f"Missing Kimi Code CLI sessions under: {sessions}")
    return [("wire", path) for path in wires] + [("state", path) for path in states]


class KimiAdapter:
    """Read metadata from both generations of Kimi wire event logs."""

    name = "kimi"

    def collect(
        self,
        sources: list[tuple[str, Path]],
        project_mappings: list[tuple[str, str]] | None = None,
    ) -> Snapshot:
        budget = ProviderInputBudget()
        return self._collect_candidates(
            (
                (machine, item)
                for machine, home in sources
                for item in _session_items(home, budget.sorted_paths)
            ),
            project_mappings or [],
            budget,
        )

    def collect_incrementally(
        self,
        sources: list[tuple[str, Path]],
        project_mappings: list[tuple[str, str]] | None = None,
    ) -> Iterator[CollectionBatch]:
        """Yield bounded batches of legacy wire logs and whole Kimi Code sessions."""
        mappings = project_mappings or []
        return iter_source_batches(
            self.name,
            sources,
            lambda home: _session_items(home, bounded_sorted_paths),
            lambda candidates: self._collect_batch(candidates, mappings),
            candidates_per_batch=INCREMENTAL_CANDIDATES_PER_BATCH,
        )

    def _collect_batch(
        self, candidates: list[tuple[str, _Item]], mappings: list[tuple[str, str]]
    ) -> Snapshot:
        budget = ProviderInputBudget()
        return self._collect_candidates(
            charge_candidates(candidates, budget), mappings, budget
        )

    def _collect_candidates(
        self,
        candidates: Iterable[tuple[str, _Item]],
        mappings: list[tuple[str, str]],
        budget: ProviderInputBudget,
    ) -> Snapshot:
        selector = CopySelector()
        malformed = 0
        for machine, (kind, path) in candidates:
            if kind == "state":
                malformed += offer_kimi_code_session(
                    selector, machine, path, mappings, budget
                )
                continue
            try:
                records, invalid = _read_wire(path, budget)
            except ProviderFileTypeError:
                malformed += 1
                continue
            malformed += invalid
            external_id = path.parent.name
            # Reserve code: for the flat Kimi Code store.
            if not label(external_id) or external_id.startswith("code:"):
                malformed += 1
                continue
            selector.offer(
                external_id,
                len(records),
                lambda machine=machine, external_id=external_id, records=records: (
                    _fragment(machine, external_id, records)
                ),
            )
        snapshot = Snapshot(provider=self.name, malformed_records=malformed)
        selector.merge_into(snapshot)
        return snapshot


def _fragment(
    machine: str, external_id: str, records: list[dict[str, Any]]
) -> Snapshot:
    fragment = Snapshot(provider="kimi")
    _normalize(fragment, machine, external_id, records)
    return fragment


def _read_wire(
    path: Path, budget: ProviderInputBudget
) -> tuple[list[dict[str, Any]], int]:
    records: list[dict[str, Any]] = []
    malformed = 0
    try:
        for raw in iter_bounded_jsonl_bytes(path, budget):
            if not raw.strip():
                continue
            try:
                value = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                malformed += 1
                continue
            if not isinstance(value, dict):
                malformed += 1
                continue
            message = mapping(value.get("message"))
            if not label(message.get("type"), 64) or not isinstance(
                message.get("payload"), dict
            ):
                # Wire metadata is not an event record.
                if value.get("type") != "metadata" or not isinstance(
                    value.get("protocol_version"), str
                ):
                    malformed += 1
                continue
            records.append(value)
    except OSError:
        raise ValueError(f"Could not read Kimi Code CLI wire log: {path}") from None
    return records, malformed


def _normalize(
    snapshot: Snapshot, machine: str, external_id: str, records: list[dict[str, Any]]
) -> None:
    conversation_id = f"kimi:{external_id}"
    turns: list[dict[str, Any]] = []
    active: dict[str, Any] | None = None
    models: set[str] = set()
    totals = empty_tokens()
    started = ended = None
    model_sequence = tool_sequence = compaction_sequence = 0

    for index, record in enumerate(records, 1):
        event_time = timestamp(record.get("timestamp"))
        started = started or event_time
        ended = event_time or ended
        message = mapping(record.get("message"))
        kind = message.get("type")
        payload = mapping(message.get("payload"))
        if kind == "TurnBegin":
            if active:
                finish_turn(active, event_time)
            active = new_turn(conversation_id, f"turn-{index}", event_time)
            turns.append(active)
        elif kind == "TurnEnd" and active:
            finish_turn(active, event_time)
        elif kind == "StepInterrupted" and active:
            finish_turn(active, event_time, "aborted")
        elif kind == "StatusUpdate":
            usage = mapping(payload.get("token_usage"))
            if usage:
                value = tokens(
                    uncached=usage.get("input_other"),
                    cached=usage.get("input_cache_read"),
                    cache_write=usage.get("input_cache_creation"),
                    visible=usage.get("output"),
                    total=usage.get("total"),
                )
                model_sequence += 1
                model = "unknown"
                models.add(model)
                add_tokens(totals, value)
                if active:
                    active["model_calls"] += 1
                    add_tokens(active, value)
                snapshot.model_calls.append(
                    {
                        "id": f"{conversation_id}:model:{model_sequence}",
                        "conversation_id": conversation_id,
                        "turn_id": active["id"] if active else None,
                        "sequence": model_sequence,
                        "timestamp": iso(event_time),
                        "model": model,
                        **value,
                    }
                )
            context_tokens = payload.get("context_tokens")
            max_context = payload.get("max_context_tokens")
            if (
                isinstance(context_tokens, int)
                and isinstance(max_context, int)
                and max_context > 0
            ):
                snapshot.context_samples.append(
                    {
                        "id": f"{conversation_id}:context:{index}",
                        "conversation_id": conversation_id,
                        "turn_id": active["id"] if active else None,
                        "sequence": index,
                        "timestamp": iso(event_time),
                        "input_tokens": max(0, context_tokens),
                        "context_window_tokens": max_context,
                    }
                )
        elif kind in {"ToolCall", "ToolCallRequest"}:
            function = mapping(payload.get("function"))
            name = label(function.get("name") or payload.get("name"))
            if name:
                tool_sequence += 1
                if active:
                    active["tool_calls"] += 1
                snapshot.tool_calls.append(
                    {
                        "id": f"{conversation_id}:tool:{tool_sequence}",
                        "conversation_id": conversation_id,
                        "turn_id": active["id"] if active else None,
                        "sequence": tool_sequence,
                        "timestamp": iso(event_time),
                        "tool_name": name,
                        "outer_tool_name": name,
                    }
                )
        elif kind == "CompactionEnd":
            compaction_sequence += 1
            snapshot.compaction_events.append(
                {
                    "id": f"{conversation_id}:compaction:{compaction_sequence}",
                    "conversation_id": conversation_id,
                    "turn_id": active["id"] if active else None,
                    "sequence": compaction_sequence,
                    "timestamp": iso(event_time),
                }
            )
    if active and active["status"] == "in-progress":
        finish_turn(active, ended, "in-progress")
    snapshot.turns.extend(turns)
    snapshot.conversations.append(
        {
            "id": conversation_id,
            "provider": "kimi",
            "external_id": external_id,
            "source_machine": machine,
            "project": "outside-project",
            "project_source": "none",
            "started_at": iso(started),
            "ended_at": iso(ended),
            "duration_seconds": max(0.0, (ended - started).total_seconds())
            if started and ended
            else None,
            "source": "wire-jsonl-v1",
            "models": sorted(models),
            "iterations": len(turns),
            "model_calls": model_sequence,
            "tool_calls": tool_sequence,
            "compactions": compaction_sequence,
            "event_count": len(records),
            "content_hash": digest_records(records),
            **totals,
        }
    )
