from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from cli_consumption.adapters._copy_selection import CopySelector
from cli_consumption.adapters._incremental import (
    INCREMENTAL_CANDIDATES_PER_BATCH,
    bounded_sorted_paths,
    charge_candidates,
    is_aggregate_limit,
    iter_source_batches,
)
from cli_consumption.adapters._shared import (
    MAX_PROVIDER_JSONL_BYTES,
    ProviderDataLimitError,
    ProviderFileTypeError,
    ProviderInputBudget,
    counter,
    glob_provider_files,
    iso,
    iter_bounded_jsonl_bytes,
    iter_bounded_prefix_bytes,
    label,
    mapping,
    project,
    provider_file_present,
    read_bounded_bytes,
    timestamp,
    tokens,
)
from cli_consumption.adapters.base import CollectionBatch
from cli_consumption.models import MAX_INTEGER, Snapshot, empty_tokens


@dataclass(slots=True)
class _Candidate:
    machine: str
    external_id: str
    metadata: dict[str, Any]
    messages: list[dict[str, Any]]
    event_count: int
    digest: str
    usage: dict[str, int]
    model: str
    aggregate_only: bool = False


def _session_paths(
    home: Path, sort: Callable[[Iterable[Path]], list[Path]]
) -> list[Path]:
    sessions = home / "logs" / "session"
    if not sessions.is_dir():
        raise ValueError(f"Missing Mistral Vibe session log directory: {sessions}")
    paths = sort(
        path.parent
        for path in glob_provider_files(sessions, "*/meta.json")
        if path.parent.name != "unified"
    )
    paths.extend(sort((sessions / "unified").glob("*/")))
    return paths


class MistralVibeAdapter:
    """Read Mistral Vibe session logs without retaining conversation content."""

    name = "mistral-vibe"

    def collect(
        self,
        sources: list[tuple[str, Path]],
        project_mappings: list[tuple[str, str]] | None = None,
    ) -> Snapshot:
        budget = ProviderInputBudget()
        return self._collect_candidates(
            (
                (machine, path)
                for machine, home in sources
                for path in _session_paths(home, budget.sorted_paths)
            ),
            project_mappings or [],
            budget,
        )

    def collect_incrementally(
        self,
        sources: list[tuple[str, Path]],
        project_mappings: list[tuple[str, str]] | None = None,
    ) -> Iterator[CollectionBatch]:
        """Yield bounded batches of whole legacy or unified session directories."""
        mappings = project_mappings or []
        return iter_source_batches(
            self.name,
            sources,
            lambda home: _session_paths(home, bounded_sorted_paths),
            lambda candidates: self._collect_batch(candidates, mappings),
            candidates_per_batch=INCREMENTAL_CANDIDATES_PER_BATCH,
        )

    def _collect_batch(
        self, candidates: list[tuple[str, Path]], mappings: list[tuple[str, str]]
    ) -> Snapshot:
        budget = ProviderInputBudget()
        return self._collect_candidates(
            charge_candidates(candidates, budget), mappings, budget
        )

    def _collect_candidates(
        self,
        candidates: Iterable[tuple[str, Path]],
        mappings: list[tuple[str, str]],
        budget: ProviderInputBudget,
    ) -> Snapshot:
        selector = CopySelector()
        malformed = 0
        for machine, session_path in candidates:
            # Legacy sessions sit directly under logs/session/, unified ones under
            # logs/session/unified/; discovery never yields a legacy "unified" ID.
            reader = (
                _read_unified
                if session_path.parent.name == "unified"
                else _read_candidate
            )
            candidate, invalid = reader(machine, session_path, budget)
            malformed += invalid
            if candidate is None:
                continue
            selector.offer(
                candidate.external_id,
                candidate.event_count,
                lambda candidate=candidate: self._fragment(candidate, mappings),
            )
        snapshot = Snapshot(provider=self.name, malformed_records=malformed)
        selector.merge_into(snapshot)
        return snapshot

    def _fragment(
        self, candidate: _Candidate, mappings: list[tuple[str, str]]
    ) -> Snapshot:
        fragment = Snapshot(provider=self.name)
        self._normalize(fragment, candidate, mappings)
        return fragment

    def _normalize(
        self,
        snapshot: Snapshot,
        source: _Candidate,
        mappings: list[tuple[str, str]],
    ) -> None:
        conversation_id = f"mistral-vibe:{source.external_id}"
        started_at = timestamp(source.metadata.get("start_time"))
        ended_at = timestamp(source.metadata.get("end_time"))
        active_turn: dict[str, Any] | None = None
        assistant_turn_ids: list[str | None] = []
        turn_number = 0
        tool_number = 0
        compaction_number = 0

        for message in source.messages:
            role = message.get("role")
            if role == "user" and message.get("injected") is not True:
                if active_turn is not None:
                    active_turn["status"] = "completed"
                turn_number += 1
                active_turn = _turn(conversation_id, message, turn_number)
                snapshot.turns.append(active_turn)
                snapshot.turn_settings.append(
                    {
                        "id": f"{conversation_id}:settings:{turn_number}",
                        "conversation_id": conversation_id,
                        "turn_id": active_turn["id"],
                        "model": None,
                        "effort": None,
                        "collaboration_mode": None,
                        "service_tier": None,
                        "context_window_tokens": None,
                    }
                )

            if message.get("context_boundary") == "compaction":
                compaction_number += 1
                snapshot.compaction_events.append(
                    {
                        "id": f"{conversation_id}:compaction:{compaction_number}",
                        "conversation_id": conversation_id,
                        "turn_id": active_turn["id"] if active_turn else None,
                        "sequence": compaction_number,
                        "timestamp": None,
                    }
                )

            if role != "assistant":
                continue
            if active_turn is not None:
                active_turn["status"] = "completed"
                active_turn["model_calls"] += 1
            assistant_turn_ids.append(active_turn["id"] if active_turn else None)
            raw_tool_calls = message.get("tool_calls")
            if not isinstance(raw_tool_calls, list):
                continue
            for raw_call in raw_tool_calls:
                function = mapping(mapping(raw_call).get("function"))
                tool_name = label(function.get("name"))
                if tool_name is None:
                    snapshot.malformed_records += 1
                    continue
                tool_number += 1
                if active_turn is not None:
                    active_turn["tool_calls"] += 1
                snapshot.tool_calls.append(
                    {
                        "id": f"{conversation_id}:tool:{tool_number}",
                        "conversation_id": conversation_id,
                        "turn_id": active_turn["id"] if active_turn else None,
                        "sequence": tool_number,
                        "timestamp": None,
                        "tool_name": tool_name,
                        "outer_tool_name": tool_name,
                    }
                )

        if source.aggregate_only and source.usage["total_tokens"] > 0:
            assistant_turn_ids.append(None)

        for sequence, turn_id in enumerate(assistant_turn_ids, 1):
            call_usage = (
                source.usage if sequence == len(assistant_turn_ids) else empty_tokens()
            )
            snapshot.model_calls.append(
                {
                    "id": f"{conversation_id}:model:{sequence}",
                    "conversation_id": conversation_id,
                    "turn_id": turn_id,
                    "sequence": sequence,
                    "timestamp": iso(ended_at)
                    if sequence == len(assistant_turn_ids)
                    else None,
                    "model": source.model,
                    **call_usage,
                }
            )

        directory = mapping(source.metadata.get("environment")).get("working_directory")
        project_name, project_source = project(
            directory if isinstance(directory, str) else None, mappings
        )
        snapshot.conversations.append(
            {
                "id": conversation_id,
                "provider": self.name,
                "external_id": source.external_id,
                "source_machine": source.machine,
                "project": project_name,
                "project_source": project_source,
                "started_at": iso(started_at),
                "ended_at": iso(ended_at),
                "duration_seconds": _duration(started_at, ended_at),
                "source": "local-session-json",
                "models": [source.model] if assistant_turn_ids else [],
                "iterations": turn_number,
                "model_calls": len(assistant_turn_ids),
                "tool_calls": tool_number,
                "compactions": compaction_number,
                "event_count": source.event_count,
                "content_hash": source.digest,
                **source.usage,
            }
        )


def _read_candidate(
    machine: str, session_path: Path, budget: ProviderInputBudget
) -> tuple[_Candidate | None, int]:
    digest = hashlib.sha256()
    try:
        metadata_bytes = read_bounded_bytes(session_path / "meta.json", budget)
        digest.update(metadata_bytes)
        metadata = json.loads(metadata_bytes)
    except (OSError, ProviderFileTypeError, json.JSONDecodeError, UnicodeDecodeError):
        return None, 1
    if not isinstance(metadata, dict):
        return None, 1
    external_id = label(metadata.get("session_id"), 512)
    if external_id is None:
        return None, 1

    messages: list[dict[str, Any]] = []
    malformed = 0
    messages_path = session_path / "messages.jsonl"
    try:
        budget.candidate(messages_path)
        for line in iter_bounded_jsonl_bytes(messages_path, budget):
            digest.update(line)
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                malformed += 1
                continue
            if not isinstance(message, dict) or not isinstance(
                message.get("role"), str
            ):
                malformed += 1
                continue
            messages.append(message)
    except (OSError, ProviderFileTypeError):
        malformed += 1

    stats = mapping(metadata.get("stats"))
    prompt_tokens = counter(stats.get("session_prompt_tokens"))
    cached_tokens = min(prompt_tokens, counter(stats.get("session_cached_tokens")))
    config = mapping(metadata.get("config"))
    return (
        _Candidate(
            machine=machine,
            external_id=external_id,
            metadata=metadata,
            messages=messages,
            event_count=len(messages),
            digest=digest.hexdigest(),
            usage=tokens(
                uncached=prompt_tokens - cached_tokens,
                cached=cached_tokens,
                visible=stats.get("session_completion_tokens"),
            ),
            model=label(config.get("active_model"), 255) or "unknown",
        ),
        malformed,
    )


def _read_unified(
    machine: str, session_path: Path, budget: ProviderInputBudget
) -> tuple[_Candidate | None, int]:
    metadata_path = session_path / "meta.json"
    summary_path = session_path / "listing-summary.json"
    current_path = session_path / "CURRENT"
    if not any(
        provider_file_present(path)
        for path in (metadata_path, summary_path, current_path)
    ):
        return None, 0

    metadata = {}
    summary: dict[str, Any] | None = None
    missing_summary = False
    malformed = 0
    digest = hashlib.sha256()
    for path in (metadata_path, summary_path):
        try:
            payload = read_bounded_bytes(path, budget)
            digest.update(payload)
            document = json.loads(payload)
        except FileNotFoundError:
            missing_summary = path == summary_path
            continue
        except (OSError, ProviderFileTypeError, ValueError, RecursionError):
            malformed += 1
            continue
        if not isinstance(document, dict):
            malformed += 1
        elif path == metadata_path:
            metadata = document
        else:
            summary = document

    entry = mapping((summary or {}).get("entry"))
    public_session = mapping(entry.get("session"))
    summary_id = label(entry.get("session_id"))
    external_id = label(metadata.get("session_id"))
    if summary is not None and (
        summary.get("summary_version") != 1
        or summary_id is None
        or (external_id is not None and external_id != summary_id)
        or label(public_session.get("id")) != summary_id
    ):
        malformed += 1
        entry = public_session = {}
        summary_id = None
    external_id = external_id or summary_id
    event_count = int(summary_id is not None)
    attribution_metadata = metadata
    if provider_file_present(current_path):
        try:
            current_bytes = read_bounded_bytes(current_path, budget)
            current = mapping(json.loads(current_bytes))
            current_id = label(current.get("session_id"))
            if current_id is None or (
                external_id is not None and current_id != external_id
            ):
                raise ValueError
            sequence = current.get("snapshot_sequence")
            if type(sequence) is not int or sequence < 0:
                raise ValueError

            # Vibe v3.2.1 _session_catalog.py:1132-1144 hashes the canonical JSON
            # body. _storage.py:7494-7513 removes the terminating LF.
            current_hash = hashlib.sha256(current_bytes.removesuffix(b"\n")).hexdigest()
            summary_key = mapping(entry.get("key"))
            journal_records = 0
            if summary_key.get("current_sha256") == current_hash:
                try:
                    journal_records = _summary_journal_records(
                        session_path, sequence, summary_key, budget
                    )
                except ProviderFileTypeError:
                    malformed += 1
            else:
                projection, runtime = _read_unified_projection(
                    session_path,
                    current,
                    current_id,
                    sequence,
                    budget,
                    digest,
                )
                runtime_metadata = runtime.get("session_metadata")
                if not isinstance(runtime_metadata, dict):
                    # The projection carries no import metadata.
                    return None, malformed + 1
                public_session = projection
                attribution_metadata = {}
                entry = {
                    "metadata": runtime_metadata,
                    "import_provenance": runtime.get("import_provenance"),
                }
            digest.update(current_bytes)
            external_id = current_id
            event_count = min(MAX_INTEGER, sequence + 1 + journal_records)
            missing_summary = False
        except (OSError, ProviderFileTypeError, ValueError, RecursionError):
            malformed += 1
    malformed += int(missing_summary)
    if external_id is None:
        return None, max(1, malformed)

    stored_metadata = mapping(entry.get("metadata"))
    if (
        stored_metadata.get("external_import") is not None
        or metadata.get("external_import") is not None
    ):
        return None, malformed

    provenance = mapping(metadata.get("import_provenance")) or mapping(
        entry.get("import_provenance")
    )
    raw_usage = public_session.get("tokenUsage")
    if raw_usage is not None and not isinstance(raw_usage, dict):
        malformed += 1
    counters = mapping(raw_usage)
    prompt_tokens = counter(counters.get("inputTokens"))
    cached_tokens = min(prompt_tokens, counter(counters.get("cachedInputTokens")))
    usage = tokens(
        uncached=prompt_tokens - cached_tokens,
        cached=cached_tokens,
        visible=counters.get("outputTokens"),
        total=counters.get("totalTokens"),
    )
    # Vibe imports legacy history with empty usage counters and assigns a new ID.
    # Only usage after the import belongs to that new conversation.
    if (
        mapping(provenance.get("source")).get("backend") == "legacy"
        and usage["total_tokens"] == 0
    ):
        return None, malformed
    config = mapping(attribution_metadata.get("config"))
    directory = mapping(attribution_metadata.get("environment")).get(
        "working_directory"
    )
    end_time = max(
        (
            value
            for value in (
                timestamp(metadata.get("end_time")),
                timestamp(public_session.get("updatedAt")),
            )
            if value is not None
        ),
        default=None,
    )
    return (
        _Candidate(
            machine=machine,
            external_id=external_id,
            metadata={
                "start_time": metadata.get("start_time")
                or public_session.get("createdAt"),
                "end_time": iso(end_time),
                "environment": {
                    "working_directory": directory or stored_metadata.get("cwd")
                },
            },
            messages=[],
            event_count=event_count,
            digest=digest.hexdigest(),
            usage=usage,
            model=(
                label(config.get("model_name"), 255)
                or label(config.get("active_model"), 255)
                or label(stored_metadata.get("active_model"), 255)
                or "unknown"
            ),
            aggregate_only=True,
        ),
        malformed,
    )


def _summary_journal_records(
    session_path: Path,
    sequence: int,
    summary_key: dict[str, Any],
    budget: ProviderInputBudget,
) -> int:
    relative_path = f"journal/{sequence + 1:016d}.jsonl"
    size = summary_key.get("journal_size")
    if (
        summary_key.get("journal_path") != relative_path
        or type(size) is not int
        or size <= 0
    ):
        return 0
    path = session_path / relative_path

    # The catalog describes a prefix of this generation's append-only journal.
    # Each LF terminates one record covered by the summary.
    try:
        if session_path.is_symlink() or path.parent.is_symlink():
            return 0
        return sum(
            block.count(b"\n")
            for block in iter_bounded_prefix_bytes(
                path, size, budget, maximum=MAX_PROVIDER_JSONL_BYTES
            )
        )
    except ProviderFileTypeError:
        raise
    except ProviderDataLimitError as error:
        # A smaller batch can read this prefix, so the batch is split instead.
        if is_aggregate_limit(error):
            raise
        return 0
    except OSError:
        return 0


def _read_unified_projection(
    session_path: Path,
    current: dict[str, Any],
    session_id: str,
    sequence: int,
    budget: ProviderInputBudget,
    digest: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    generation = current.get("generation")
    if (
        current.get("store_format") != "mistral.vibe.unified-session-store/v1"
        or not isinstance(generation, str)
        or len(generation) != 16
        or not generation.isascii()
        or not generation.isdecimal()
    ):
        raise ValueError
    directory = session_path / "generations" / generation
    if any(path.is_symlink() for path in (session_path, directory.parent, directory)):
        raise ValueError
    payload = read_bounded_bytes(directory / "projection-state.json", budget)
    projection = mapping(json.loads(payload))
    session = mapping(mapping(projection.get("snapshot")).get("session"))
    if (
        projection.get("projection_state_version") != 1
        or projection.get("session_id") != session_id
        or projection.get("snapshot_sequence") != sequence
        or session.get("id") != session_id
    ):
        raise ValueError
    runtime = {}
    try:
        runtime_payload = read_bounded_bytes(directory / "runtime-state.json", budget)
    except FileNotFoundError:
        pass
    else:
        runtime = mapping(json.loads(runtime_payload))
        if (
            runtime.get("session_id") != session_id
            or runtime.get("snapshot_sequence") != sequence
        ):
            raise ValueError
        digest.update(runtime_payload)
    digest.update(payload)
    return session, runtime


def _turn(
    conversation_id: str, message: dict[str, Any], sequence: int
) -> dict[str, Any]:
    external_id = label(message.get("message_id"), 512) or f"turn-{sequence}"
    return {
        "id": f"{conversation_id}:{external_id}",
        "conversation_id": conversation_id,
        "external_id": external_id,
        "started_at": None,
        "ended_at": None,
        "status": "in-progress",
        "duration_ms": None,
        "time_to_first_token_ms": None,
        "model_calls": 0,
        "tool_calls": 0,
        **empty_tokens(),
    }


def _duration(started_at: datetime | None, ended_at: datetime | None) -> float | None:
    if started_at is None or ended_at is None:
        return None
    return max(0.0, (ended_at - started_at).total_seconds())
