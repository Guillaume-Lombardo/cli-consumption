from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import groupby
from pathlib import Path
from typing import Any

from cli_consumption import models
from cli_consumption.adapters._copilot_retry import (
    RetryCoverage,
    observed_retry_episodes,
    retry_event_metadata,
    retry_resume_boundary,
    summarize_retry_links,
)
from cli_consumption.adapters._incremental import (
    INCREMENTAL_CANDIDATES_PER_BATCH,
    bounded_sorted_paths,
    charge_candidates,
    iter_source_batches,
)
from cli_consumption.adapters._shared import (
    MAX_BIGINT as MAX_BIGINT,
)
from cli_consumption.adapters._shared import (
    MAX_PROVIDER_JSONL_BYTES,
    ProviderDataLimitError,
    ProviderFileDisappearedError,
    ProviderFileTypeError,
    ProviderInputBudget,
    basic_label,
    glob_provider_files,
    hold_provider_subdirectory,
    iter_bounded_jsonl_bytes,
)
from cli_consumption.adapters._shared import (
    add_tokens as _add_tokens,
)
from cli_consumption.adapters.base import CollectionBatch
from cli_consumption.copy_rank import ReadCandidateRank, snapshot_copy_rank
from cli_consumption.file_parse_cache import (
    ACTIVE_FILE_CACHE,
    ACTIVE_NORMALIZATION_VERSION,
)
from cli_consumption.models import (
    _SNAPSHOT_COLLECTIONS,
    Snapshot,
    SnapshotValidationError,
    empty_tokens,
)

_ACTIVE_JOURNAL = "events.jsonl"
_ARCHIVE_NAME = re.compile(r"events\.([0-9]{1,20})\.jsonl")
_MAX_JOURNAL_FILES = 32


@dataclass(slots=True)
class _Candidate:
    machine: str
    external_id: str
    event_count: int
    digest: str


@dataclass(slots=True)
class _Journal:
    events: list[dict[str, Any]]
    session_id: str | None
    previous_file: str | None
    malformed: int
    digest: str


def _session_heads(
    home: Path, sort: Callable[[Iterable[Path]], list[Path]]
) -> Iterator[Path]:
    try:
        sessions = (home / "session-state").resolve(strict=True)
        if not sessions.is_dir():
            raise ValueError
    except (OSError, RuntimeError, ValueError):
        raise ValueError("Missing GitHub Copilot CLI session-state directory") from None
    paths = sort(glob_provider_files(sessions, "*/events*.jsonl"))
    for _, journals in groupby(paths, key=lambda path: path.parent):
        head: Path | None = None
        latest = -1
        for path in journals:
            if path.name == _ACTIVE_JOURNAL:
                head = path
                break
            match = _ARCHIVE_NAME.fullmatch(path.name)
            if match and (number := int(match[1])) > latest:
                head, latest = path, number
        if head is not None:
            yield head


class CopilotAdapter:
    """Read GitHub Copilot CLI session metadata without retaining content."""

    name = "copilot"

    def inspect_retry_links(self, homes: list[Path]) -> dict[str, int | None]:
        """Return aggregate coverage from original, unsplit local journals."""
        budget = ProviderInputBudget()
        selected: dict[str, RetryCoverage | None] = {}
        observed: dict[str, set[str]] = defaultdict(set)
        unknown = 0
        for home in homes:
            for path in _session_heads(home, budget.sorted_paths):
                try:
                    with hold_provider_subdirectory(path.parent) as directory_fd:
                        journal = _read_journal(
                            path, budget, directory_fd, audit_only=True
                        )
                except (OSError, ProviderDataLimitError):
                    unknown += 1
                    continue
                session_id = journal.session_id
                if session_id is None:
                    unknown += 1
                    continue
                observed[session_id].update(observed_retry_episodes(journal.events))
                result = (
                    summarize_retry_links(journal.events, session_id)
                    if path.name == _ACTIVE_JOURNAL and journal.malformed == 0
                    else None
                )
                if session_id in selected and selected[session_id] != result:
                    selected[session_id] = None
                else:
                    selected[session_id] = result

        measured = [result for result in selected.values() if result is not None]
        episodes = sum(result.episodes for result in measured)
        episode_journals = Counter(
            episode
            for episodes_for_session in observed.values()
            for episode in episodes_for_session
        )
        linked = sum(
            episode_journals[episode] == 1
            for result in measured
            for episode, _, _ in result.links
        )
        return {
            "linked_user_turn_retries": None,
            "linked_permission_recovery_retries": linked or None,
            "journals_with_supported_prefix": len(measured),
            "unavailable_journals": len(selected) + unknown - len(measured),
            "observed_recovery_episodes": episodes,
            "unresolved_recovery_episodes": episodes - linked,
        }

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
                for path in _session_heads(home, budget.sorted_paths)
            ),
            project_mappings or [],
            budget,
        )

    def collect_incrementally(
        self,
        sources: list[tuple[str, Path]],
        project_mappings: list[tuple[str, str]] | None = None,
    ) -> Iterator[CollectionBatch]:
        return iter_source_batches(
            self.name,
            sources,
            lambda home: _session_heads(home, bounded_sorted_paths),
            lambda candidates: self._collect_batch(candidates, project_mappings or []),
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
        selected: dict[str, tuple[ReadCandidateRank, Snapshot | None, int]] = {}
        duplicates = malformed = selected_records = 0
        for machine, path in candidates:
            before = budget.file_bytes
            try:
                with hold_provider_subdirectory(path.parent) as directory_fd:
                    journal = _read_chain(path, budget, directory_fd)
            except (OSError, ProviderFileDisappearedError, ProviderFileTypeError):
                malformed += 1
                continue
            malformed += journal.malformed
            session_id = journal.session_id
            if session_id is None:
                malformed += 1
                continue
            event_count = len(journal.events)
            previous = selected.get(session_id)
            if previous is not None:
                duplicates += 1
                if event_count < previous[0][0]:
                    continue
            candidate = _Candidate(machine, session_id, event_count, journal.digest)
            try:
                fragment = self._normalize_candidate(
                    path,
                    budget,
                    budget.file_bytes - before,
                    candidate,
                    journal,
                    mappings,
                )
            except SnapshotValidationError as error:
                if error.code != "snapshot_too_large":
                    raise
                rank: ReadCandidateRank = (event_count, True)
                fragment = None
            else:
                rank = (event_count, False, snapshot_copy_rank(fragment))
            if previous is None or rank > previous[0]:
                count = (
                    sum(len(getattr(fragment, name)) for name in _SNAPSHOT_COLLECTIONS)
                    if fragment is not None
                    else 0
                )
                selected_records += count - (previous[2] if previous is not None else 0)
                if selected_records > models.MAX_SNAPSHOT_RECORDS:
                    raise SnapshotValidationError("snapshot_too_large")
                selected[session_id] = (rank, fragment, count)

        snapshot = Snapshot(
            provider=self.name,
            duplicate_conversations=duplicates,
            malformed_records=malformed,
        )
        for session_id in sorted(selected):
            _, fragment, _ = selected[session_id]
            if fragment is None:
                raise SnapshotValidationError("snapshot_too_large")
            snapshot.malformed_records += fragment.malformed_records
            for collection in _SNAPSHOT_COLLECTIONS:
                getattr(snapshot, collection).extend(getattr(fragment, collection))
        return snapshot

    def _normalize_candidate(
        self,
        path: Path,
        budget: ProviderInputBudget,
        bytes_parsed: int,
        candidate: _Candidate,
        journal: _Journal,
        mappings: list[tuple[str, str]],
    ) -> Snapshot:
        cache = ACTIVE_FILE_CACHE.get() if not journal.malformed else None
        probe = None
        if cache is not None:
            with suppress(OSError, ProviderDataLimitError):
                probe = cache.probe(
                    self.name,
                    ACTIVE_NORMALIZATION_VERSION.get(),
                    candidate.machine,
                    path,
                    mappings,
                )
        if cache is not None and probe is not None:
            hit = cache.lookup(
                probe,
                path,
                budget,
                MAX_PROVIDER_JSONL_BYTES,
                verified_read=(journal.digest, bytes_parsed),
            )
            if hit is not None:
                return hit.snapshot
        fragment = Snapshot(provider=self.name)
        self._normalize(fragment, candidate, journal.events, mappings)
        if cache is not None and probe is not None:
            cache.remember(
                probe, path, journal.digest, bytes_parsed, fragment, read_malformed=0
            )
        return fragment

    def _normalize(
        self,
        snapshot: Snapshot,
        source: _Candidate,
        events: list[dict[str, Any]],
        mappings: list[tuple[str, str]],
    ) -> None:
        conversation_id = f"copilot:{source.external_id}"
        timestamps: list[datetime] = []
        turns: dict[str, dict[str, Any]] = {}
        turn_models: dict[str, set[str]] = {}
        tools: dict[str, tuple[str | None, datetime | None, str]] = {}
        compactions: list[tuple[str | None, datetime | None]] = []
        active: str | None = None
        latest_shutdown: tuple[int, datetime | None, dict[str, Any]] | None = None
        selected_model: str | None = None
        reasoning_effort: str | None = None

        for index, event in enumerate(events, 1):
            timestamp = _timestamp(event.get("timestamp"))
            if timestamp is not None:
                timestamps.append(timestamp)
            event_type = event.get("type")
            data = event.get("data")
            if not isinstance(event_type, str) or not isinstance(data, dict):
                snapshot.malformed_records += 1
                continue

            if event_type == "session.start" and _root_event(event):
                selected_model = (
                    _label(data.get("selectedModel"), 255) or selected_model
                )
                reasoning_effort = (
                    _bounded_label(data.get("reasoningEffort"), 64) or reasoning_effort
                )

            if event_type == "user.message" and _root_event(event):
                if active is not None:
                    _finish_turn(turns[active], timestamp)
                external_id = _label(event.get("id"), 512) or f"turn-{len(turns) + 1}"
                if external_id in turns:
                    external_id = f"turn-{len(turns) + 1}"
                active = external_id
                turns[active] = {
                    "id": f"{conversation_id}:{external_id}",
                    "conversation_id": conversation_id,
                    "external_id": external_id,
                    "started_at": _iso(timestamp),
                    "ended_at": None,
                    "status": "in-progress",
                    "duration_ms": None,
                    "time_to_first_token_ms": None,
                    "model_calls": 0,
                    "tool_calls": 0,
                    **empty_tokens(),
                }
                turn_models[active] = set()
                continue

            if event_type == "assistant.message" and _root_event(event):
                model = _label(data.get("model"), 255)
                if active is not None:
                    if model is not None:
                        turn_models[active].add(model)
                    turns[active]["ended_at"] = (
                        _iso(timestamp) or turns[active]["ended_at"]
                    )
                continue

            if event_type == "assistant.turn_end" and _root_event(event):
                if active is not None:
                    turns[active]["status"] = "completed"
                    turns[active]["ended_at"] = (
                        _iso(timestamp) or turns[active]["ended_at"]
                    )
                continue

            if event_type == "tool.execution_start" and _root_event(event):
                name = _label(data.get("toolName"), 512)
                if name is None:
                    snapshot.malformed_records += 1
                    continue
                key = _label(data.get("toolCallId"), 512) or f"event-{index}"
                tools.setdefault(key, (active, timestamp, name))
                continue

            if (
                event_type == "session.compaction_complete"
                and _root_event(event)
                and data.get("success") is True
            ):
                compactions.append((active, timestamp))
                continue

            if event_type == "session.shutdown" and _root_event(event):
                if not isinstance(data.get("modelMetrics"), dict):
                    snapshot.malformed_records += 1
                    continue
                candidate = (index, timestamp, data)
                if latest_shutdown is None or candidate[0] > latest_shutdown[0]:
                    latest_shutdown = candidate

        ended_at = max(timestamps, default=None)
        if active is not None:
            _finish_turn(turns[active], ended_at)
            if (
                latest_shutdown is not None
                and latest_shutdown[2].get("shutdownType") == "error"
                and turns[active]["status"] != "completed"
            ):
                turns[active]["status"] = "aborted"

        totals = empty_tokens()
        models: set[str] = set()
        if latest_shutdown is not None:
            _, shutdown_at, shutdown = latest_shutdown
            model_metrics = shutdown["modelMetrics"]
            model_sequence = 0
            for model_value, metric in sorted(model_metrics.items()):
                model = _label(model_value, 255)
                tokens = _usage(metric)
                if model is None or tokens is None:
                    snapshot.malformed_records += 1
                    continue
                models.add(model)
                _add_tokens(totals, tokens)
                model_sequence += 1
                snapshot.model_calls.append(
                    {
                        "id": f"{conversation_id}:model:{model}",
                        "conversation_id": conversation_id,
                        "turn_id": None,
                        "sequence": model_sequence,
                        "timestamp": _iso(shutdown_at),
                        "model": model,
                        **tokens,
                    }
                )

        for observed in turn_models.values():
            models.update(observed)
        if selected_model is not None:
            models.add(selected_model)

        for sequence, (turn_key, timestamp, name) in enumerate(tools.values(), 1):
            turn = turns.get(turn_key or "")
            if turn:
                turn["tool_calls"] += 1
            snapshot.tool_calls.append(
                {
                    "id": f"{conversation_id}:tool:{sequence}",
                    "conversation_id": conversation_id,
                    "turn_id": turn["id"] if turn else None,
                    "sequence": sequence,
                    "timestamp": _iso(timestamp),
                    "tool_name": name,
                    "outer_tool_name": name,
                }
            )

        for sequence, (turn_key, timestamp) in enumerate(compactions, 1):
            turn = turns.get(turn_key or "")
            snapshot.compaction_events.append(
                {
                    "id": f"{conversation_id}:compaction:{sequence}",
                    "conversation_id": conversation_id,
                    "turn_id": turn["id"] if turn else None,
                    "sequence": sequence,
                    "timestamp": _iso(timestamp),
                }
            )

        for key, turn in turns.items():
            snapshot.turns.append(turn)
            observed_models = turn_models[key]
            snapshot.turn_settings.append(
                {
                    "id": f"{conversation_id}:settings:{key}",
                    "conversation_id": conversation_id,
                    "turn_id": turn["id"],
                    "model": (
                        next(iter(observed_models))
                        if len(observed_models) == 1
                        else None
                    ),
                    "effort": reasoning_effort,
                    "collaboration_mode": None,
                    "service_tier": None,
                    "context_window_tokens": None,
                }
            )

        started_at = min(timestamps, default=None)
        project, project_source = _project(events, mappings)
        model_call_count = len(
            [
                call
                for call in snapshot.model_calls
                if call["conversation_id"] == conversation_id
            ]
        )
        snapshot.conversations.append(
            {
                "id": conversation_id,
                "provider": self.name,
                "external_id": source.external_id,
                "source_machine": source.machine,
                "project": project,
                "project_source": project_source,
                "started_at": _iso(started_at),
                "ended_at": _iso(ended_at),
                "duration_seconds": (
                    (ended_at - started_at).total_seconds()
                    if started_at and ended_at
                    else None
                ),
                "source": "local-jsonl",
                "models": sorted(models),
                "iterations": len(turns),
                "model_calls": model_call_count,
                "tool_calls": len(tools),
                "compactions": len(compactions),
                "event_count": source.event_count,
                "content_hash": source.digest,
                **totals,
            }
        )


def _read_chain(
    path: Path, budget: ProviderInputBudget, directory_fd: int | None
) -> _Journal:
    head = _read_journal(path, budget, directory_fd)
    if head.previous_file is None:
        return head

    fragments = [head]
    visited = {path.name}
    malformed = head.malformed
    previous_file = head.previous_file
    while previous_file is not None:
        if previous_file in visited or len(fragments) >= _MAX_JOURNAL_FILES:
            malformed += 1
            break
        budget.item()
        try:
            previous = _read_journal(
                path.with_name(previous_file), budget, directory_fd
            )
        except (OSError, ProviderFileDisappearedError, ProviderFileTypeError):
            malformed += 1
            break
        malformed += previous.malformed
        if previous.session_id != head.session_id:
            malformed += 1
            break
        visited.add(previous_file)
        fragments.append(previous)
        previous_file = previous.previous_file

    digest = hashlib.sha256()
    events: list[dict[str, Any]] = []
    seen: set[str] = set()
    for fragment in reversed(fragments):
        digest.update(bytes.fromhex(fragment.digest))
        ids: set[str] = set()
        for event in fragment.events:
            event_id = _label(event.get("id"), 512)
            if event_id in seen:
                continue
            events.append(event)
            if event_id is not None:
                ids.add(event_id)
        seen.update(ids)
    return _Journal(events, head.session_id, None, malformed, digest.hexdigest())


def _read_journal(
    path: Path,
    budget: ProviderInputBudget,
    directory_fd: int | None,
    *,
    audit_only: bool = False,
) -> _Journal:
    digest = None if audit_only else hashlib.sha256()
    events: list[dict[str, Any]] = []
    session_id = linked_id = checkpoint_id = previous_file = None
    ambiguous_link = False
    malformed = 0
    records = 0
    lines = iter_bounded_jsonl_bytes(path, budget, directory_fd=directory_fd)
    while True:
        try:
            line = next(lines, None)
        except ProviderDataLimitError:
            if not audit_only:
                raise
            # Retain episode claims already seen in the unavailable prefix.
            malformed += 1
            break
        if line is None:
            break
        if digest is not None:
            digest.update(line)
        if audit_only and not line.endswith(b"\n"):
            malformed += 1
            break
        if not line.strip():
            continue
        if audit_only:
            records += 1
            if records > models.MAX_SNAPSHOT_RECORDS:
                malformed += 1
                break
        try:
            event = json.loads(
                line, object_pairs_hook=_unique_keys if audit_only else None
            )
        except (ValueError, RecursionError):
            malformed += 1
            continue
        if not isinstance(event, dict):
            malformed += 1
            continue
        if audit_only:
            event = retry_event_metadata(event)
            if retry_resume_boundary(event):
                # Resume does not establish a version for the following records.
                events.append(event)
                break

        event_type = event.get("type")
        checkpoint = event.get("checkpoint") is True
        data = event.get("data")
        if event_type == "session.journal_link":
            if audit_only:
                # The audit qualifies original, unrotated journals only.
                malformed += 1
                continue
            if checkpoint or not _root_event(event):
                continue
            if not isinstance(data, dict):
                malformed += 1
                continue
            owner = _label(data.get("sessionId"), 512)
            name = data.get("previousFile")
            if (
                owner is None
                or not isinstance(name, str)
                or not _ARCHIVE_NAME.fullmatch(name)
            ):
                linked_id = linked_id or owner
                malformed += 1
                continue
            if previous_file is not None and (linked_id, previous_file) != (
                owner,
                name,
            ):
                ambiguous_link = True
            else:
                linked_id, previous_file = owner, name
            continue
        if (
            event_type == "session.start"
            and isinstance(data, dict)
            and _root_event(event)
        ):
            if checkpoint:
                checkpoint_id = checkpoint_id or _label(data.get("sessionId"), 512)
            else:
                session_id = session_id or _label(data.get("sessionId"), 512)
        if not checkpoint or (
            audit_only and event_type == "session.permission_recovery"
        ):
            events.append(event)

    if ambiguous_link or (
        previous_file is not None and session_id is not None and linked_id != session_id
    ):
        malformed += 1
        previous_file = None
    return _Journal(
        events,
        session_id or linked_id or checkpoint_id,
        previous_file,
        malformed,
        digest.hexdigest() if digest is not None else "",
    )


def _unique_keys(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _usage(metric: Any) -> dict[str, int] | None:
    if not isinstance(metric, dict) or not isinstance(
        (usage := metric.get("usage")), dict
    ):
        return None
    raw_input = _counter(usage.get("inputTokens"))
    cached = min(raw_input, _counter(usage.get("cacheReadTokens")))
    cache_write = min(raw_input - cached, _counter(usage.get("cacheWriteTokens")))
    output = _counter(usage.get("outputTokens"))
    reasoning = min(output, _counter(usage.get("reasoningTokens")))
    return {
        "input_tokens": raw_input,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": cache_write,
        "output_tokens": output,
        "reasoning_output_tokens": reasoning,
        "total_tokens": min(MAX_BIGINT, raw_input + output),
        "uncached_input_tokens": raw_input - cached - cache_write,
        "visible_output_tokens": output - reasoning,
        "unattributed_tokens": 0,
    }


def _project(
    events: list[dict[str, Any]], mappings: list[tuple[str, str]]
) -> tuple[str, str]:
    for event in events:
        if event.get("type") == "session.start" and isinstance(
            (data := event.get("data")), dict
        ):
            context = data.get("context")
            cwd = context.get("cwd") if isinstance(context, dict) else None
        elif event.get("type") == "session.context_changed" and isinstance(
            (data := event.get("data")), dict
        ):
            cwd = data.get("cwd")
        else:
            continue
        if not isinstance(cwd, str):
            continue
        normalized = cwd.replace("\\", "/").rstrip("/")
        for name, prefix in sorted(
            mappings, key=lambda item: len(item[1]), reverse=True
        ):
            normalized_prefix = prefix.replace("\\", "/").rstrip("/")
            if normalized == normalized_prefix or normalized.startswith(
                normalized_prefix + "/"
            ):
                return name, "mapping"
    return "outside-project", "none"


def _root_event(event: dict[str, Any]) -> bool:
    return event.get("agentId") is None


def _finish_turn(turn: dict[str, Any], fallback: datetime | None) -> None:
    turn["ended_at"] = turn["ended_at"] or _iso(fallback)
    start, end = _timestamp(turn["started_at"]), _timestamp(turn["ended_at"])
    if start and end:
        turn["duration_ms"] = max(0, int((end - start).total_seconds() * 1000))


def _label(value: Any, limit: int) -> str | None:
    return basic_label(value, limit)


def _bounded_label(value: Any, limit: int) -> str | None:
    return _label(value, limit)


def _counter(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if not math.isfinite(value) or value < 0:
        return 0
    return min(int(value), MAX_BIGINT)


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value else None
