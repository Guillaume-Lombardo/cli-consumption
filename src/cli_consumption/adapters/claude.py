from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path
from typing import Any

from cli_consumption import models
from cli_consumption.adapters._incremental import (
    INCREMENTAL_CANDIDATES_PER_BATCH,
    MAX_INCREMENTAL_LISTING,
    bounded_sorted_paths,
    charge_candidates,
    is_per_file_limit,
    iter_collection_batches,
)
from cli_consumption.adapters._shared import (
    MAX_BIGINT as MAX_BIGINT,
)
from cli_consumption.adapters._shared import (
    MAX_PROVIDER_JSONL_BYTES,
    ProviderDataLimitError,
    ProviderFileTypeError,
    ProviderInputBudget,
    iter_bounded_jsonl_bytes,
    provider_file_present,
    read_bounded_bytes,
)
from cli_consumption.adapters._shared import (
    add_tokens as _add_tokens,
)
from cli_consumption.adapters._shared import (
    basic_label as _label,
)
from cli_consumption.adapters._shared import (
    counter as _counter,
)
from cli_consumption.adapters.base import CollectionBatch
from cli_consumption.copy_rank import snapshot_copy_rank
from cli_consumption.file_parse_cache import (
    ACTIVE_FILE_CACHE,
    ACTIVE_NORMALIZATION_VERSION,
)
from cli_consumption.models import Snapshot, empty_tokens


class ClaudeAdapter:
    """Read Claude Code transcript metadata while discarding conversation content."""

    name = "claude"

    def collect(
        self,
        sources: list[tuple[str, Path]],
        project_mappings: list[tuple[str, str]] | None = None,
    ) -> Snapshot:
        budget = ProviderInputBudget()
        transcripts: list[_Transcript] = []
        for machine, home in sources:
            projects = home / "projects"
            if not projects.is_dir():
                raise ValueError(f"Missing Claude Code projects directory: {projects}")
            paths = chain(
                projects.glob("*/*.jsonl"),
                projects.glob("*/*/subagents/**/agent-*.jsonl"),
            )
            transcripts.extend(
                _classify(machine, projects, path)
                for path in budget.sorted_paths(paths)
            )
        selected, duplicates, malformed = self._select(
            transcripts, project_mappings or [], budget
        )
        return self._snapshot(selected, duplicates, malformed)

    def collect_incrementally(
        self,
        sources: list[tuple[str, Path]],
        project_mappings: list[tuple[str, str]] | None = None,
    ) -> Iterator[CollectionBatch]:
        """Yield bounded batches whose results equal one collection.

        A first pass reads each transcript only until it knows the identities that
        duplicate selection and replay filtering use. Every transcript sharing one
        of those identities, across all sources and project directories, lands in
        the same indivisible batch group, so each group is normalized exactly as a
        single collection would normalize it. Relationships are owned by their
        child conversation, so a batch needs no whole provider/source-machine graph.
        """
        mappings = project_mappings or []
        for _, home in sources:
            if not (home / "projects").is_dir():
                raise ValueError("Missing Claude Code projects directory")
        yielded = False
        for batch in iter_collection_batches(
            _transcript_groups(sources),
            lambda items: self._collect_batch(items, mappings),
            candidates_per_batch=INCREMENTAL_CANDIDATES_PER_BATCH,
        ):
            yielded = True
            yield batch
        if not yielded:
            yield CollectionBatch(Snapshot(provider=self.name), frozenset())

    def _collect_batch(
        self, transcripts: list[_Transcript], mappings: list[tuple[str, str]]
    ) -> Snapshot:
        budget = ProviderInputBudget()
        selected, duplicates, malformed = self._select(
            list(charge_candidates(transcripts, budget)), mappings, budget
        )
        return self._snapshot(selected, duplicates, malformed)

    def _snapshot(
        self, selected: dict[str, _Selection], duplicates: int, malformed: int
    ) -> Snapshot:
        snapshot = Snapshot(
            provider=self.name,
            duplicate_conversations=duplicates,
            malformed_records=malformed,
        )
        for _, records, edge in selected.values():
            for name in _RECORD_COLLECTIONS:
                getattr(snapshot, name).extend(getattr(records, name))
            if edge is not None:
                snapshot.subagents.append(edge)
        return snapshot

    def _select(
        self,
        transcripts: list[_Transcript],
        mappings: list[tuple[str, str]],
        budget: ProviderInputBudget,
    ) -> tuple[dict[str, _Selection], int, int]:
        # Each file is read once. Only the normalized, content-free records of the
        # most complete copy of each session or subagent are retained between files.
        selected: dict[str, _Selection] = {}
        retained_records = 0
        retained_message_ids = 0
        duplicates = malformed = 0
        sessions = [item for item in transcripts if not item.agent]
        agents = [item for item in transcripts if item.agent]

        # Sidechain transcripts can replay parent responses. Only the response
        # identifiers of possible parent sessions are kept, and
        # only until agent transcripts have been read.
        parents = {item.parent for item in agents if item.parent is not None}
        has_legacy_agents = any(item.parent is None for item in agents)
        parent_messages: dict[str, set[str]] = {}
        cache = ACTIVE_FILE_CACHE.get() if not has_legacy_agents else None
        version = ACTIVE_NORMALIZATION_VERSION.get()

        def could_win(key: str, event_count: int) -> bool:
            nonlocal duplicates
            previous = selected.get(key)
            if previous is None:
                return True
            duplicates += 1
            return event_count >= previous[0][0]

        def choose(key: str, records: Snapshot, *, edge_count: int = 0) -> bool:
            nonlocal retained_records
            previous = selected.get(key)
            if previous is not None:
                if snapshot_copy_rank(records) <= snapshot_copy_rank(previous[1]):
                    return False
                retained_records -= sum(
                    len(getattr(previous[1], name)) for name in _RECORD_COLLECTIONS
                ) + int(previous[2] is not None)
                for name in _RECORD_COLLECTIONS:
                    getattr(previous[1], name).clear()
            retained_records += (
                sum(len(getattr(records, name)) for name in _RECORD_COLLECTIONS)
                + edge_count
            )
            if retained_records > models.MAX_SNAPSHOT_RECORDS:
                raise models.SnapshotValidationError("snapshot_too_large")
            return True

        for item in sessions:
            before = budget.file_bytes
            probe = None
            try:
                hit = None
                if cache is not None:
                    probe = cache.probe(
                        self.name, version, item.machine, item.path, mappings
                    )
                    hit = cache.lookup(
                        probe,
                        item.path,
                        budget,
                        MAX_PROVIDER_JSONL_BYTES,
                        # Parent replays need response IDs which are deliberately
                        # absent from cached fragments.
                        accept=lambda fragment: (
                            fragment.conversations[0]["external_id"] not in parents
                        ),
                    )
                if hit is None:
                    events, content_hash, session_id, invalid = _load_events(
                        item.path, budget
                    )
                    rank = (len(events), content_hash)
                else:
                    events = []
                    record = hit.snapshot.conversations[0]
                    session_id = record["external_id"]
                    rank = (record["event_count"], record["content_hash"])
                    invalid = hit.read_malformed
            except ProviderFileTypeError:
                malformed += 1
                continue
            malformed += invalid
            if not could_win(session_id, rank[0]):
                del events
                continue
            if hit is not None:
                records = hit.snapshot
            else:
                records = Snapshot(provider=self.name)
                self._read(records, item.machine, events, rank, session_id, mappings)
                if (
                    cache is not None
                    and probe is not None
                    and session_id not in parents
                ):
                    cache.remember(
                        probe,
                        item.path,
                        rank[1],
                        budget.file_bytes - before,
                        records,
                        read_malformed=invalid,
                    )
            if not choose(session_id, records):
                del events
                continue
            if session_id in parents or has_legacy_agents:
                retained_message_ids -= len(parent_messages.pop(session_id, set()))
                identifiers = _message_ids(
                    events, models.MAX_SNAPSHOT_RECORDS - retained_message_ids
                )
                parent_messages[session_id] = identifiers
                retained_message_ids += len(identifiers)
                del identifiers
            del events
            selected[session_id] = (rank, records, None)

        for item in agents:
            try:
                events, content_hash, session_id, invalid = _load_events(
                    item.path, budget
                )
            except ProviderFileTypeError:
                malformed += 1
                continue
            malformed += invalid
            if item.parent is None and not any(
                _label(event.get("sessionId"), 512) for event in events
            ):
                malformed += 1
                del events
                continue
            session_id = item.parent or session_id
            agent_id = _agent_id(events, item.path)
            external_id = _label(f"{session_id}:agent:{agent_id}", 512)
            if agent_id is None or external_id is None:
                malformed += 1
                del events
                continue
            rank = (len(events), content_hash)
            if not could_win(external_id, rank[0]):
                del events
                continue
            replayed = parent_messages.get(session_id, set())
            records = Snapshot(provider=self.name)
            self._read(
                records,
                item.machine,
                [event for event in events if not _replays(event, replayed)],
                rank,
                external_id,
                mappings,
                sidechain=True,
            )
            del events
            if not choose(external_id, records, edge_count=1):
                continue
            try:
                role = _agent_role(item.path, budget)
            except ProviderFileTypeError:
                malformed += 1
                role = "unspecified"
            edge = _subagent_edge(
                self.name,
                item.machine,
                session_id,
                external_id,
                records,
                role,
            )
            selected[external_id] = (rank, records, edge)
        return selected, duplicates, malformed

    def _read(
        self,
        snapshot: Snapshot,
        machine: str,
        events: list[dict[str, Any]],
        selection: tuple[int, str],
        session_id: str,
        mappings: list[tuple[str, str]],
        *,
        sidechain: bool = False,
    ) -> None:
        event_count, digest = selection
        conversation_id = f"claude:{session_id}"
        timestamps = [
            value
            for event in events
            if (value := _timestamp(event.get("timestamp"))) is not None
        ]
        started_at, ended_at = (
            min(timestamps, default=None),
            max(timestamps, default=None),
        )
        turns: dict[str, dict[str, Any]] = {}
        turn_models: dict[str, set[str]] = {}
        active: str | None = None
        # request/message ID -> the most complete fragment of that response
        calls: dict[str, _Call] = {}
        tools: dict[str, tuple[str | None, datetime | None, str]] = {}
        compactions = 0

        for index, event in enumerate(events, 1):
            timestamp = _timestamp(event.get("timestamp"))
            if _starts_turn(event, sidechain=sidechain):
                if active is not None:
                    _finish_turn(turns[active], timestamp)
                external_id = _label(event.get("uuid"), 512) or f"turn-{len(turns) + 1}"
                if external_id in turns:
                    external_id = f"turn-{len(turns) + 1}"
                active = external_id
                turns[active] = {
                    "id": f"{conversation_id}:{active}",
                    "conversation_id": conversation_id,
                    "external_id": active,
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

            if event.get("type") == "system" and event.get("subtype") in {
                "compact",
                "compact_boundary",
            }:
                compactions += 1
                snapshot.compaction_events.append(
                    {
                        "id": f"{conversation_id}:compaction:{compactions}",
                        "conversation_id": conversation_id,
                        "turn_id": turns[active]["id"] if active else None,
                        "sequence": compactions,
                        "timestamp": _iso(timestamp),
                    }
                )

            if event.get("type") != "assistant" or not isinstance(
                (message := event.get("message")), dict
            ):
                continue
            if active:
                turn = turns[active]
                turn["ended_at"] = _iso(timestamp) or turn["ended_at"]
                turn["status"] = (
                    "aborted" if event.get("isApiErrorMessage") is True else "completed"
                )
            model = _label(message.get("model"), 255) or "unknown"
            call_key = (
                _label(event.get("requestId"), 512)
                or _label(message.get("id"), 512)
                or _label(event.get("uuid"), 512)
                or f"event-{index}"
            )
            if isinstance((usage := message.get("usage")), dict):
                primary = _UsageCall(model, *_usage(usage))
                advisors = _advisor_usages(usage)
                rank = (
                    message.get("stop_reason") is not None,
                    sum(sum(item.tokens.values()) for item in (primary, *advisors)),
                    index,
                )
                previous = calls.get(call_key)
                if previous is None or rank > previous.rank:
                    calls[call_key] = _Call(
                        rank,
                        index,
                        active,
                        timestamp,
                        (primary, *advisors),
                        _response_key(message, event),
                    )
            if not isinstance((content := message.get("content")), list):
                continue
            for block_index, block in enumerate(content, 1):
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name = _label(block.get("name"), 512)
                if name:
                    key = _label(block.get("id"), 512) or (
                        f"{call_key}:{block_index}:{name}"
                    )
                    tools.setdefault(key, (active, timestamp, name))

        if active:
            _finish_turn(turns[active], ended_at)

        totals = empty_tokens()
        models: set[str] = set()
        call_count = 0
        for call in sorted(calls.values(), key=lambda row: row.index):
            turn = turns.get(call.turn or "")
            # The response's own usage comes first, then each advisor sub-inference
            # in provider order. All share the response's turn and timestamp.
            for position, usage_call in enumerate(call.usages):
                call_count += 1
                models.add(usage_call.model)
                if turn:
                    turn["model_calls"] += 1
                    if position == 0:
                        # Turn settings describe the executing model, not advisors.
                        turn_models[call.turn or ""].add(usage_call.model)
                    _add_tokens(turn, usage_call.tokens)
                _add_tokens(totals, usage_call.tokens)
                snapshot.model_calls.append(
                    {
                        "id": f"{conversation_id}:model:{call_count}",
                        "conversation_id": conversation_id,
                        "turn_id": turn["id"] if turn else None,
                        "sequence": call_count,
                        "timestamp": _iso(call.timestamp),
                        "model": usage_call.model,
                        **usage_call.tokens,
                        "cache_write_1h_input_tokens": usage_call.cache_write_1h,
                        "dedup_key": _dedup_key(call.response, position),
                    }
                )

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

        for key, turn in turns.items():
            snapshot.turns.append(turn)
            observed_models = turn_models[key]
            snapshot.turn_settings.append(
                {
                    "id": f"{conversation_id}:settings:{key}",
                    "conversation_id": conversation_id,
                    "turn_id": turn["id"],
                    "model": next(iter(observed_models))
                    if len(observed_models) == 1
                    else None,
                    "effort": None,
                    "collaboration_mode": None,
                    "service_tier": None,
                    "context_window_tokens": None,
                }
            )

        project, project_source = _project(events, mappings)
        snapshot.conversations.append(
            {
                "id": conversation_id,
                "provider": self.name,
                "external_id": session_id,
                "source_machine": machine,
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
                "model_calls": call_count,
                "tool_calls": len(tools),
                "compactions": compactions,
                "event_count": event_count,
                "content_hash": digest,
                **totals,
            }
        )


_RECORD_COLLECTIONS = (
    "conversations",
    "turns",
    "model_calls",
    "tool_calls",
    "turn_settings",
    "compaction_events",
)


_Selection = tuple[tuple[int, str], Snapshot, dict[str, Any] | None]


@dataclass(frozen=True, slots=True)
class _UsageCall:
    """Normalized usage billed under one model."""

    model: str
    tokens: dict[str, int]
    cache_write_1h: int | None


@dataclass(frozen=True, slots=True)
class _Call:
    """The selected fragment of one response and the model calls it reports."""

    rank: tuple[bool, int, int]
    index: int
    turn: str | None
    timestamp: datetime | None
    usages: tuple[_UsageCall, ...]
    # Transient provider identifiers of the response; only their digest is emitted.
    response: tuple[str, str] | None


@dataclass(frozen=True, slots=True)
class _Transcript:
    machine: str
    path: Path
    agent: bool
    parent: str | None


def _classify(machine: str, projects: Path, path: Path) -> _Transcript:
    parts = path.relative_to(projects).parts
    agent = (len(parts) >= 4 and parts[2] == "subagents") or path.name.startswith(
        "agent-"
    )
    return _Transcript(
        machine=machine,
        path=path,
        agent=agent,
        parent=_nested_agent_session(parts) if agent else None,
    )


def _transcript_groups(
    sources: list[tuple[str, Path]],
) -> Iterator[list[_Transcript]]:
    """Group transcripts by every identity shared during one collection.

    In a single collection a session copy interacts with other transcripts only
    through its selection key (its session ID), and a subagent copy only through its
    selection key and the session ID it is filtered against. Joining those keys
    into connected components across all sources and project directories yields
    groups with no interaction between them, so normalizing each group alone is
    exactly the single-collection result. Members keep the single-collection order:
    source order, then sorted paths.
    """
    members: list[tuple[int, Path, _Transcript, str | None]] = []
    roots: dict[str, str] = {}

    def find(key: str) -> str:
        roots.setdefault(key, key)
        while roots[key] != key:
            roots[key] = roots[roots[key]]
            key = roots[key]
        return key

    for index, (machine, home) in enumerate(sources):
        projects = home / "projects"
        paths = bounded_sorted_paths(
            chain(
                projects.glob("*/*.jsonl"),
                projects.glob("*/*/subagents/**/agent-*.jsonl"),
            )
        )
        if len(members) + len(paths) > MAX_INCREMENTAL_LISTING:
            raise ProviderDataLimitError("provider_incremental_listing_limit_exceeded")
        for path in paths:
            item = _classify(machine, projects, path)
            try:
                key, parent = _identity(item)
            except ProviderFileTypeError:
                # The batch still processes this isolated candidate so a refusal is
                # counted and the type is checked again at the actual read.
                key, parent = None, None
            except ProviderDataLimitError as error:
                if not is_per_file_limit(error):
                    raise
                # Its batch hits the same per-file limit, isolates this candidate,
                # and skips and counts it as oversized.
                key, parent = None, None
            if key is not None and parent is not None:
                roots[find(key)] = find(parent)
            members.append((index, path, item, key))

    groups: dict[str, list[tuple[int, Path, _Transcript]]] = {}
    isolated: list[list[tuple[int, Path, _Transcript]]] = []
    for index, path, item, key in members:
        if key is None:
            isolated.append([(index, path, item)])
        else:
            groups.setdefault(find(key), []).append((index, path, item))
    ordered = sorted(
        [*groups.values(), *isolated], key=lambda group: (group[0][0], group[0][1])
    )
    for group in ordered:
        yield [item for _, _, item in group]


def _identity(item: _Transcript) -> tuple[str | None, str | None]:
    """Return the selection key and, for a subagent, its parent session ID.

    Reads only until the labels used by ``_load_events`` and ``_agent_id`` are
    found; the whole file is read only when one is absent. ``None`` marks a
    transcript that a single collection skips as malformed.
    """
    session_label, agent_label, digest = _scan_identity(
        item.path,
        session=not item.agent or item.parent is None,
        agent=item.agent,
    )
    if not item.agent:
        key = (
            session_label
            or _label(item.path.stem, 512)
            or f"session-{(digest or '')[:24]}"
        )
        return key, None
    parent = item.parent or session_label
    stem = item.path.stem
    agent_id = agent_label or (
        _label(stem.removeprefix("agent-"), 255) if stem.startswith("agent-") else None
    )
    if parent is None or agent_id is None:
        return None, None
    external_id = _label(f"{parent}:agent:{agent_id}", 512)
    return (external_id, parent) if external_id is not None else (None, None)


def _scan_identity(
    path: Path, *, session: bool, agent: bool
) -> tuple[str | None, str | None, str | None]:
    budget = ProviderInputBudget()
    digest = hashlib.sha256()
    session_label = agent_label = None
    lines = iter_bounded_jsonl_bytes(path, budget)
    try:
        for line in lines:
            digest.update(line)
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(event, dict):
                continue
            if session and session_label is None:
                session_label = _label(event.get("sessionId"), 512)
            if agent and agent_label is None:
                agent_label = _label(event.get("agentId"), 255)
            if (not session or session_label is not None) and (
                not agent or agent_label is not None
            ):
                return session_label, agent_label, None
    finally:
        # Stopping early must still release the no-follow descriptor.
        close = getattr(lines, "close", None)
        if close is not None:
            close()
    return session_label, agent_label, digest.hexdigest()


MAX_AGENT_METADATA_BYTES = 64 * 1024
_AGENT_ROLE_ALIASES = {
    "explore": "research",
    "general-purpose": "worker",
    "plan": "planning",
}
_TURN_STATUS_TO_SUBAGENT_STATUS = {
    "aborted": "aborted",
    "completed": "completed",
    "in-progress": "in-progress",
}


def _nested_agent_session(parts: tuple[str, ...]) -> str | None:
    # parts is relative to projects/: <project>/<session>/subagents/.../agent-*.jsonl
    if len(parts) < 4 or parts[2] != "subagents":
        return None
    return _label(parts[1], 512)


def _agent_id(events: list[dict[str, Any]], path: Path) -> str | None:
    for event in events:
        if (agent_id := _label(event.get("agentId"), 255)) is not None:
            return agent_id
    stem = path.stem
    return (
        _label(stem.removeprefix("agent-"), 255) if stem.startswith("agent-") else None
    )


def _message_ids(events: list[dict[str, Any]], capacity: int) -> set[str]:
    identifiers: set[str] = set()
    for event in events:
        if event.get("type") != "assistant" or not isinstance(
            (message := event.get("message")), dict
        ):
            continue
        identifier = _label(message.get("id"), 512)
        if identifier is None or identifier in identifiers:
            continue
        if len(identifiers) >= capacity:
            raise ProviderDataLimitError("provider_record_limit_exceeded")
        identifiers.add(identifier)
    return identifiers


def _response_key(
    message: dict[str, Any], event: dict[str, Any]
) -> tuple[str, str] | None:
    """Return the response and request identifiers shared by copies of a response.

    Claude Code copies a response into resumed and forked transcripts under the
    same ``message.id`` and ``requestId``. A response without a message identifier
    cannot be matched across transcripts and is always counted.
    """
    message_id = _label(message.get("id"), 512)
    if message_id is None:
        return None
    return message_id, _label(event.get("requestId"), 512) or ""


def _dedup_key(response: tuple[str, str] | None, position: int) -> str | None:
    """Digest one billed usage of a response for reporting-time deduplication.

    ``position`` separates the executing model's usage (0) from each advisor
    iteration of the same response. Raw identifiers never leave the adapter.
    """
    if response is None:
        return None
    # JSON keeps the encoding unambiguous whatever characters the identifiers hold.
    payload = json.dumps(["claude", *response, position], ensure_ascii=True)
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def _replays(event: dict[str, Any], parent_messages: set[str]) -> bool:
    message = event.get("message")
    return (
        event.get("type") == "assistant"
        and isinstance(message, dict)
        and _label(message.get("id"), 512) in parent_messages
    )


def _agent_role(path: Path, budget: ProviderInputBudget) -> str:
    metadata = path.with_name(f"{path.stem}.meta.json")
    if not provider_file_present(budget.candidate(metadata)):
        return "unspecified"
    try:
        value = json.loads(
            read_bounded_bytes(metadata, budget, MAX_AGENT_METADATA_BYTES)
        )
    except (json.JSONDecodeError, UnicodeDecodeError):
        return "unspecified"
    except ProviderDataLimitError as error:
        # Optional metadata never blocks collection; aggregate limits still apply.
        if str(error) != "provider_file_too_large":
            raise
        return "unspecified"
    agent_type = value.get("agentType") if isinstance(value, dict) else None
    if not isinstance(agent_type, str) or not agent_type.strip():
        return "unspecified"
    return _AGENT_ROLE_ALIASES.get(agent_type.strip().casefold(), "other")


def _subagent_edge(
    provider: str,
    machine: str,
    parent_id: str,
    child_id: str,
    records: Snapshot,
    role: str,
) -> dict[str, Any]:
    conversation = records.conversations[0]
    status = (
        _TURN_STATUS_TO_SUBAGENT_STATUS.get(records.turns[-1]["status"], "unknown")
        if records.turns
        else "unknown"
    )
    return {
        "id": f"claude:{machine}:{child_id}",
        "provider": provider,
        "source_machine": machine,
        "parent_thread_id": parent_id,
        "child_thread_id": child_id,
        "status": status,
        "created_at_ms": _epoch_ms(conversation["started_at"]),
        "updated_at_ms": _epoch_ms(conversation["ended_at"]),
        "agent_role": role,
        "tokens_used": conversation["total_tokens"],
    }


def _epoch_ms(value: object) -> int | None:
    timestamp = _timestamp(value)
    return int(timestamp.timestamp() * 1000) if timestamp is not None else None


def _load_events(
    path: Path, budget: ProviderInputBudget
) -> tuple[list[dict[str, Any]], str, str, int]:
    digest = hashlib.sha256()
    events: list[dict[str, Any]] = []
    malformed = 0
    session_id: str | None = None
    for line in iter_bounded_jsonl_bytes(path, budget):
        digest.update(line)
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            malformed += 1
            continue
        if not isinstance(event, dict):
            malformed += 1
            continue
        events.append(event)
        session_id = session_id or _label(event.get("sessionId"), 512)
    content_hash = digest.hexdigest()
    session_id = session_id or _label(path.stem, 512) or f"session-{content_hash[:24]}"
    return events, content_hash, session_id, malformed


def _starts_turn(event: dict[str, Any], *, sidechain: bool = False) -> bool:
    if (
        event.get("type") != "user"
        or event.get("isMeta") is True
        or (event.get("isSidechain") is True and not sidechain)
        or event.get("toolUseResult") is not None
        or not isinstance((message := event.get("message")), dict)
    ):
        return False
    content = message.get("content")
    if isinstance(content, str):
        return True
    if not isinstance(content, list):
        return False
    types = {str(item.get("type")) for item in content if isinstance(item, dict)}
    return bool(types - {"tool_result"})


def _usage(value: dict[str, Any]) -> tuple[dict[str, int], int | None]:
    """Normalize one Anthropic usage object and its one-hour cache-write share.

    ``output_tokens`` stays the inclusive output total. The optional
    ``output_tokens_details.thinking_tokens`` is its reasoning subset, bounded by
    the total when a record is inconsistent; the remainder is visible output.
    """
    uncached = _counter(value.get("input_tokens"))
    cached = _counter(value.get("cache_read_input_tokens"))
    cache_write = _counter(value.get("cache_creation_input_tokens"))
    output = _counter(value.get("output_tokens"))
    details = value.get("output_tokens_details")
    reasoning = min(
        output,
        _counter(details.get("thinking_tokens")) if isinstance(details, dict) else 0,
    )
    input_tokens = min(MAX_BIGINT, uncached + cached + cache_write)
    tokens = {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": cache_write,
        "output_tokens": output,
        "reasoning_output_tokens": reasoning,
        "total_tokens": min(MAX_BIGINT, input_tokens + output),
        "uncached_input_tokens": uncached,
        "visible_output_tokens": output - reasoning,
        "unattributed_tokens": 0,
    }
    return tokens, _cache_write_1h(value.get("cache_creation"), cache_write)


def _cache_write_1h(breakdown: object, cache_write: int) -> int | None:
    """Return the one-hour subset of cache writes, or ``None`` when unreported.

    ``cache_creation_input_tokens`` remains the authoritative cache-write total. A
    missing, non-numeric, or negative one-hour count is unreported rather than a
    measured zero; a count above the total is bounded by it.
    """
    if not isinstance(breakdown, dict):
        return None
    value = breakdown.get("ephemeral_1h_input_tokens")
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or (isinstance(value, float) and not math.isfinite(value))
        or value < 0
    ):
        return None
    return min(int(value), cache_write)


def _advisor_usages(usage: dict[str, Any]) -> tuple[_UsageCall, ...]:
    """Return advisor sub-inferences reported in ``usage.iterations``.

    Advisor iterations are billed under their own model and are excluded from the
    top-level usage, which covers only the executing model. Executor ``message``
    and ``fallback_message`` iterations already make up that top-level usage, and
    server-side ``compaction`` iterations are out of scope, so no other type is
    counted here.
    """
    iterations = usage.get("iterations")
    if not isinstance(iterations, list):
        return ()
    return tuple(
        _UsageCall(_label(iteration.get("model"), 255) or "unknown", *_usage(iteration))
        for iteration in iterations
        if isinstance(iteration, dict) and iteration.get("type") == "advisor_message"
    )


def _project(
    events: list[dict[str, Any]], mappings: list[tuple[str, str]]
) -> tuple[str, str]:
    for event in events:
        if not isinstance((cwd := event.get("cwd")), str):
            continue
        cwd = cwd.replace("\\", "/").rstrip("/")
        for name, prefix in sorted(
            mappings, key=lambda item: len(item[1]), reverse=True
        ):
            prefix = prefix.replace("\\", "/").rstrip("/")
            if cwd == prefix or cwd.startswith(prefix + "/"):
                return name, "mapping"
    return "outside-project", "none"


def _finish_turn(turn: dict[str, Any], fallback: datetime | None) -> None:
    start = _timestamp(turn["started_at"])
    end = _timestamp(turn["ended_at"]) or fallback
    # Transcript order can differ from timestamp order, including for user turns.
    if start and end and end < start:
        end = None
    turn["ended_at"] = _iso(end)
    if start and end:
        turn["duration_ms"] = int((end - start).total_seconds() * 1000)


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _iso(value: object) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None
