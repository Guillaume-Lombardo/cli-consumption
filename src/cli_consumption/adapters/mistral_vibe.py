from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import defaultdict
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
    is_per_file_limit,
    iter_source_batches,
)
from cli_consumption.adapters._shared import (
    MAX_PROVIDER_JSON_BYTES,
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

logger = logging.getLogger(__name__)
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_MISSING_IDENTITY = object()
_MAX_LEGACY_PARENT_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _Relationship:
    parent: str | None
    root: str | None
    can_parent: bool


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
    relationship: _Relationship
    aggregate_only: bool = False


class _LegacyParents:
    """Resolve legacy IDs using the bounded discovery listing for one source."""

    def __init__(self, directories: list[Path]) -> None:
        self._directories = directories
        self._paths: dict[str, Iterator[Path]] | None = None
        self._relationships: dict[str, _Relationship] = {}
        self._limited_prefixes: set[str] = set()
        self._budget = ProviderInputBudget(max_read_bytes=_MAX_LEGACY_PARENT_BYTES)

    def find(self, parent_id: str) -> tuple[_Relationship | None, bool]:
        """Return verified metadata and whether the lookup ran out of budget."""
        if self._paths is None:
            paths: dict[str, list[Path]] = defaultdict(list)
            for path in self._directories:
                # Vibe appends an underscore and up to eight ID characters.
                name = path.name
                for index in range(max(0, len(name) - 9), len(name) - 1):
                    if name[index] == "_":
                        paths[name[index + 1 :]].append(path)
            self._paths = {prefix: iter(matches) for prefix, matches in paths.items()}

        if parent_id in self._relationships:
            return self._relationships[parent_id], False
        prefix = parent_id[:8]
        if prefix in self._limited_prefixes:
            return None, True
        for path in self._paths.get(prefix, ()):
            if path.is_symlink() or path.parent.is_symlink():
                continue
            remaining = self._budget.remaining_file_bytes()
            if not remaining:
                self._limited_prefixes.add(prefix)
                return None, True
            maximum = min(MAX_PROVIDER_JSON_BYTES, remaining - 1)
            try:
                # The reader uses one byte to detect truncation. Count it
                # inside the source-wide lookup budget as well.
                data = read_bounded_bytes(
                    path / "meta.json",
                    self._budget,
                    maximum=maximum,
                    read_ahead=False,
                )
                metadata = mapping(json.loads(data))
            except (OSError, ProviderDataLimitError, ValueError, RecursionError):
                # If the sentinel disqualified an oversized file, the lookup
                # is only limited if another candidate still needs reading.
                if (
                    maximum < MAX_PROVIDER_JSON_BYTES
                    and self._budget.remaining_file_bytes() == 0
                ):
                    self._limited_prefixes.add(prefix)
                    return None, True
                continue
            session_id = _session_id(metadata.get("session_id"))
            if session_id is not None and session_id[:8] == prefix:
                self._relationships.setdefault(
                    session_id, _relationship(session_id, metadata)
                )
                if session_id == parent_id:
                    return self._relationships[session_id], False
        return None, False


_Location = tuple[Path, _LegacyParents | None]


def _session_paths(
    sessions: Path, sort: Callable[[Iterable[Path]], list[Path]]
) -> Iterator[_Location]:
    if not sessions.is_dir():
        raise ValueError("Missing Mistral Vibe session log directory")
    legacy = sort(
        path.parent
        for path in glob_provider_files(sessions, "*/meta.json")
        if path.parent.name != "unified"
    )
    legacy_parents = _LegacyParents(legacy)
    yield from ((path, legacy_parents) for path in legacy)
    yield from ((path, None) for path in sort((sessions / "unified").glob("*/")))


class MistralVibeAdapter:
    """Read Mistral Vibe session logs without retaining conversation content."""

    name = "mistral-vibe"
    source_subdirectory = "logs/session"

    def collect(
        self,
        sources: list[tuple[str, Path]],
        project_mappings: list[tuple[str, str]] | None = None,
    ) -> Snapshot:
        budget = ProviderInputBudget()
        return self._collect_candidates(
            (
                (machine, location)
                for machine, home in sources
                for location in _session_paths(
                    home / self.source_subdirectory, budget.sorted_paths
                )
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
            lambda home: _session_paths(
                home / self.source_subdirectory, bounded_sorted_paths
            ),
            lambda candidates: self._collect_batch(candidates, mappings),
            candidates_per_batch=INCREMENTAL_CANDIDATES_PER_BATCH,
        )

    def _collect_batch(
        self,
        candidates: list[tuple[str, _Location]],
        mappings: list[tuple[str, str]],
    ) -> Snapshot:
        budget = ProviderInputBudget()
        return self._collect_candidates(
            charge_candidates(candidates, budget), mappings, budget
        )

    def _collect_candidates(
        self,
        candidates: Iterable[tuple[str, _Location]],
        mappings: list[tuple[str, str]],
        budget: ProviderInputBudget,
    ) -> Snapshot:
        selector = CopySelector()
        malformed = 0
        missing_legacy_parents = 0
        limited_legacy_parents = 0
        unified_parents: dict[tuple[Path, str], _Relationship | None] = {}
        # A child still fits on its own when a batch splits. Bound the parent
        # lookups separately so they cannot make that candidate indivisible.
        parent_budget = ProviderInputBudget()
        for machine, (session_path, legacy_parents) in candidates:
            reader = _read_unified if legacy_parents is None else _read_candidate
            candidate, invalid = reader(machine, session_path, budget)
            malformed += invalid
            if candidate is None:
                continue
            parent_id = candidate.relationship.parent
            if parent_id is not None and parent_id != candidate.external_id:
                if legacy_parents is None:
                    key = (session_path.parent, parent_id)
                    if key not in unified_parents:
                        unified_parents[key] = _read_unified_parent(*key, parent_budget)
                    parent = unified_parents[key]
                else:
                    parent, limited = legacy_parents.find(parent_id)
                    if parent is None:
                        limited_legacy_parents += int(limited)
                        missing_legacy_parents += int(not limited)
                if (
                    parent is None
                    or not parent.can_parent
                    or (
                        candidate.relationship.root is not None
                        and candidate.relationship.root != (parent.root or parent_id)
                    )
                ):
                    parent_id = None
            else:
                parent_id = None
            selector.offer(
                candidate.external_id,
                candidate.event_count,
                lambda candidate=candidate, parent_id=parent_id: self._fragment(
                    candidate, mappings, parent_id
                ),
            )
        snapshot = Snapshot(provider=self.name, malformed_records=malformed)
        selector.merge_into(snapshot)
        if missing_legacy_parents or limited_legacy_parents:
            logger.warning(
                "mistral_vibe_legacy_parent_lookup missing=%d limit_reached=%d",
                missing_legacy_parents,
                limited_legacy_parents,
            )
        return snapshot

    def _fragment(
        self,
        candidate: _Candidate,
        mappings: list[tuple[str, str]],
        parent_id: str | None,
    ) -> Snapshot:
        fragment = Snapshot(provider=self.name)
        self._normalize(fragment, candidate, mappings)
        if parent_id is not None:
            fragment.subagents.append(
                {
                    "id": f"{self.name}:{candidate.machine}:{candidate.external_id}",
                    "provider": self.name,
                    "source_machine": candidate.machine,
                    "parent_thread_id": parent_id,
                    "child_thread_id": candidate.external_id,
                    "status": "unknown",
                    "created_at_ms": _as_epoch_ms(candidate.metadata.get("start_time")),
                    "updated_at_ms": _as_epoch_ms(candidate.metadata.get("end_time")),
                    "agent_role": "unspecified",
                    "tokens_used": candidate.usage["total_tokens"],
                }
            )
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


class MistralVibeSessionRootAdapter(MistralVibeAdapter):
    """Read the session directory selected by the local root override."""

    source_subdirectory = ""


def _session_id(value: object) -> str | None:
    return value if isinstance(value, str) and _SESSION_ID.fullmatch(value) else None


def _relationship(
    session_id: str,
    metadata: dict[str, Any],
    *,
    sidecar: dict[str, Any] | None = None,
    identity: object = _MISSING_IDENTITY,
) -> _Relationship:
    root = metadata.get("root_session_id")
    root_id = _session_id(root)
    if root is not None and root_id is None:
        return _Relationship(None, None, False)
    if identity is _MISSING_IDENTITY:
        parent = metadata.get(
            "parent_session_id", (sidecar or {}).get("parent_session_id")
        )
        return _Relationship(_session_id(parent), root_id, parent is None)

    parent = metadata.get("parent_session_id")
    if (
        not isinstance(identity, dict)
        or identity.get("session_id") != session_id
        or root_id is None
        or identity.get("root_session_id") != root_id
        or identity.get("parent_session_id") != parent
        or type(identity.get("depth")) is not int
    ):
        return _Relationship(None, None, False)

    kind, depth = identity.get("kind"), identity["depth"]
    if kind == "root" and depth == 0 and parent is None and root_id == session_id:
        return _Relationship(None, root_id, True)
    parent_id = _session_id(parent)
    if parent_id is None or parent_id == session_id:
        return _Relationship(None, None, False)
    if kind == "subagent" and depth == 1 and root_id != session_id:
        return _Relationship(parent_id, root_id, False)
    return _Relationship(None, root_id, kind == "fork" and depth == 0)


def _read_unified_parent(
    directory: Path, parent_id: str, budget: ProviderInputBudget
) -> _Relationship | None:
    path = directory / parent_id
    if directory.is_symlink() or path.is_symlink():
        return None
    try:
        candidate, _ = _read_unified("", path, budget, parent_lookup=True)
    except ProviderDataLimitError as error:
        if not is_per_file_limit(error):
            raise
        return None
    if candidate is not None and candidate.external_id == parent_id:
        return candidate.relationship
    return None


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
            relationship=_relationship(external_id, metadata),
        ),
        malformed,
    )


def _read_unified(
    machine: str,
    session_path: Path,
    budget: ProviderInputBudget,
    *,
    parent_lookup: bool = False,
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
    current: dict[str, Any] | None = None
    current_bytes = b""
    if provider_file_present(current_path):
        try:
            current_bytes = read_bounded_bytes(current_path, budget)
            current = mapping(json.loads(current_bytes))
        except (OSError, ProviderFileTypeError, ValueError, RecursionError):
            malformed += 1
        if current is not None and "layout" in current:
            if not parent_lookup:
                logger.warning("mistral_vibe_unsupported_session_layout")
            return None, malformed + 1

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
    if current is not None:
        try:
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
                    if not parent_lookup:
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
                    "identity": runtime.get("identity", _MISSING_IDENTITY),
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
            relationship=_relationship(
                external_id,
                stored_metadata,
                sidecar=attribution_metadata,
                identity=entry.get("identity", _MISSING_IDENTITY),
            ),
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


def _as_epoch_ms(value: object) -> int | None:
    instant = timestamp(value)
    if instant is None:
        return None
    milliseconds = round(instant.timestamp() * 1000)
    return milliseconds if milliseconds >= 0 else None
