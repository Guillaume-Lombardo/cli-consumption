"""Read the flat, per-agent Kimi Code 2.x Wire 1.0 through 1.5 store."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeGuard

from cli_consumption.adapters._copy_selection import CopySelector
from cli_consumption.adapters._shared import (
    ProviderDataLimitError,
    ProviderFileTypeError,
    ProviderInputBudget,
    add_tokens,
    basic_label,
    counter,
    digest_records,
    finish_turn,
    glob_provider_files,
    iso,
    iter_bounded_jsonl_bytes,
    mapping,
    new_turn,
    project,
    read_json,
    timestamp,
    tokens,
)
from cli_consumption.adapters.base import UnsupportedProviderFormat
from cli_consumption.models import (
    MAX_MODELS_PER_CONVERSATION,
    Snapshot,
    empty_tokens,
)

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
# Upstream import writers (session import and legacy migration) emit only these
# records, never usage, loop events, or compactions, and never a prompt turn ID.
_IMPORTED_RECORDS = frozenset(
    (
        "turn.prompt",
        "context.append_message",
        "turn.ended",
        "task.started",
        "task.terminated",
        "token_counting.measured",
        "tools.update_store",
    )
)
# SessionSource in Kimi Code's session-import package.
_IMPORT_SOURCES = frozenset(("claude-code", "codex"))
_CHILD_RECORDS = (
    "turns",
    "model_calls",
    "tool_calls",
    "work_items",
    "context_samples",
    "turn_settings",
    "compaction_events",
)


def offer_kimi_code_session(
    selector: CopySelector,
    machine: str,
    path: Path,
    mappings: list[tuple[str, str]],
    budget: ProviderInputBudget,
) -> int:
    """Offer each conversation of one session directory; return malformed records.

    A session directory is read as one unit because its relationships need the
    state file and every agent wire. Each conversation copy is then selected on its
    own with the storage rank, together with the relationship naming it as child.
    """
    result = _read_session(machine, path, mappings, budget)
    fragments: dict[str, Snapshot] = {}
    for row in result.conversations:
        fragment = Snapshot(provider="kimi")
        fragment.conversations.append(row)
        fragments[row["id"]] = fragment
    for name in _CHILD_RECORDS:
        for record in getattr(result, name):
            getattr(fragments[record["conversation_id"]], name).append(record)
    for edge in result.subagents:
        fragments[f"kimi:{edge['child_thread_id']}"].subagents.append(edge)
    for fragment in fragments.values():
        row = fragment.conversations[0]
        selector.offer(
            row["external_id"], row["event_count"], lambda fragment=fragment: fragment
        )
    return result.malformed_records


def _identifier(value: object) -> str | None:
    if isinstance(value, str) and _ID.fullmatch(value):
        return value
    return None


def _turn_id(value: object) -> str | None:
    if type(value) is int and 0 <= value <= 2**53 - 1:
        return str(value)
    return _identifier(value)


def _wire_label(value: object, maximum: int) -> str | None:
    safe = basic_label(value, maximum)
    return safe if safe and ":/" not in safe else None


def _read_session(
    machine: str,
    path: Path,
    mappings: list[tuple[str, str]],
    budget: ProviderInputBudget,
) -> Snapshot:
    result = Snapshot(provider="kimi")
    if any(directory.is_symlink() for directory in path.parents[:3]):
        raise ProviderDataLimitError("provider_directory_symlink_not_allowed")
    try:
        state = mapping(read_json(path, budget))
    except (OSError, ProviderFileTypeError, ValueError, RecursionError):
        state = {}
    session_id = _identifier(state.get("id"))
    if session_id is None or (
        state.get("custom") is not None and not isinstance(state["custom"], dict)
    ):
        result.malformed_records += 1
        return result
    forked = state.get("forkedFrom") is not None
    if forked:
        # A fork copies its source's wires and ``custom`` object, import marker
        # included, and only its records after the last ``forked`` marker are its
        # own: the import marker describes the source, not the fork (G1L-900).
        imported = None
        if _identifier(state["forkedFrom"]) is None:
            result.malformed_records += 1
    else:
        imported = _import_marker(mapping(state.get("custom")))
        if imported == "ambiguous":
            result.malformed_records += 1

    cwd = state.get("cwd")
    project_name, project_source = project(
        cwd if isinstance(cwd, str) else None, mappings
    )
    agents = mapping(state.get("agents"))
    agent_rows: dict[str, tuple[dict[str, Any], str]] = {}
    for wire in budget.sorted_paths(
        glob_provider_files(path.parent / "agents", "*/wire.jsonl")
    ):
        if wire.parent.is_symlink() or wire.parents[1].is_symlink():
            raise ProviderDataLimitError("provider_directory_symlink_not_allowed")
        agent_id = _identifier(wire.parent.name)
        if agent_id is None:
            result.malformed_records += 1
            continue
        external_id = f"code:{session_id}"
        if agent_id != "main":
            external_id = f"{external_id}:agent:{agent_id}"
        agent = _read_agent(
            result,
            wire,
            budget,
            agent_id,
            external_id,
            imported=imported is not None,
            forked=forked,
        )
        if agent is not None:
            row, _ = agent
            row.update(
                source_machine=machine,
                project=project_name,
                project_source=project_source,
                # The project comes from the state file, not the hashed wire, so
                # copies that differ only by it must not tie in the copy rank.
                content_hash=digest_records(
                    (row["content_hash"], project_name, project_source)
                ),
            )
            agent_rows[agent_id] = agent
            result.conversations.append(row)

    for agent_id, (row, status) in agent_rows.items():
        meta = mapping(agents.get(agent_id))
        parent_id = mapping(meta.get("labels")).get("parentAgentId") or meta.get(
            "parentAgentId"
        )
        if parent_id is None and meta.get("type") == "sub":
            parent_id = "main"
        parent = agent_rows.get(_identifier(parent_id) or "")
        if agent_id == "main" or parent is None or parent[0] is row:
            continue
        result.subagents.append(
            {
                "id": f"kimi:{machine}:{row['external_id']}",
                "provider": "kimi",
                "source_machine": machine,
                "parent_thread_id": parent[0]["external_id"],
                "child_thread_id": row["external_id"],
                "status": status,
                "created_at_ms": _as_epoch_ms(row["started_at"]),
                "updated_at_ms": _as_epoch_ms(row["ended_at"]),
                "agent_role": "unspecified",
                "tokens_used": row["total_tokens"],
            }
        )
    return result


def _import_marker(custom: dict[str, Any]) -> str | None:
    """Return ``imported``, ``ambiguous``, or ``None`` for a session's import marker.

    Kimi Code marks a migrated kimi-cli session with ``imported_from_kimi_cli: true``
    and a Claude Code or Codex import with ``imported_from: <source>``. Any other
    value of either key, except false or null, is ambiguous and handled as an import.
    """
    legacy, source = custom.get("imported_from_kimi_cli"), custom.get("imported_from")
    if legacy is True or (type(source) is str and source in _IMPORT_SOURCES):
        return "imported"
    if any(value is not None and value is not False for value in (legacy, source)):
        return "ambiguous"
    return None


def _imported_record(kind: str, record: dict[str, Any]) -> bool:
    """Whether a record has the shape an upstream import writer produces."""
    if kind == "turn.prompt":
        return "turnId" not in record
    return kind in _IMPORTED_RECORDS


def _as_epoch_ms(value: object) -> int | None:
    time = timestamp(value)
    return round(time.timestamp() * 1000) if time else None


def _event_time(value: object) -> datetime | None:
    if not _nonnegative_number(value) or value > 253_402_300_799_999:
        return None
    return datetime.fromtimestamp(value / 1000, UTC)


@dataclass
class _Segment:
    """Normalized state of one wire, from its start or from a ``forked`` marker."""

    rows: Snapshot = field(default_factory=lambda: Snapshot(provider="kimi"))
    counts: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(("model", "tool", "compaction"), 0)
    )
    totals: dict[str, int] = field(default_factory=empty_tokens)
    models: set[str] = field(default_factory=set)
    turns: dict[str, dict[str, Any]] = field(default_factory=dict)
    active: dict[str, Any] | None = None
    started: datetime | None = None
    ended: datetime | None = None
    # Events of the whole wire, copied history and the metadata line included, as
    # before forks were separated: the copy rank compares event counts first, so a
    # corrected copy must keep the count of the copy it replaces (G1L-679).
    event_count: int = 1
    # Time of the ``forked`` record that started this segment.
    forked_at: datetime | None = None
    digest: list[dict[str, Any]] = field(default_factory=list)


def _read_agent(
    result: Snapshot,
    wire: Path,
    budget: ProviderInputBudget,
    agent_id: str,
    external_id: str,
    *,
    imported: bool = False,
    forked: bool = False,
) -> tuple[dict[str, Any], str] | None:
    """Normalize one agent wire; copied history of an import or fork is skipped.

    Import writers produce the whole wire at once, before Kimi Code appends to it,
    so its import copy is the prefix of records shaped like theirs. Usage records
    never belong to it, so post-import usage is counted exactly once.

    A fork copies each source wire, its own ``forked`` records from earlier forks
    included, and appends one ``forked`` record before writing its own. In a fork,
    each ``forked`` record therefore starts the wire over: only the records after
    the last one, and their malformed lines, belong to this session, while the event
    count still covers the whole wire. A fork wire without its own records keeps a
    conversation without usage, so it replaces a copy stored before forks were
    separated. A wire without a marker is a subagent the fork started itself and is
    read in full. Outside a fork, ``forked`` is read like any other record.
    """
    conversation_id = f"kimi:{external_id}"
    import_copy = imported
    segment = _Segment()
    wire_minor = None
    try:
        for raw in iter_bounded_jsonl_bytes(wire, budget):
            if not raw.strip():
                continue
            try:
                record = mapping(json.loads(raw))
            except (ValueError, RecursionError):
                record = {}
            kind = record.get("type")
            if not isinstance(kind, str):
                segment.rows.malformed_records += 1
                continue
            if wire_minor is None:
                if kind != "metadata" or not isinstance(
                    record.get("protocol_version"), str
                ):
                    result.malformed_records += segment.rows.malformed_records + 1
                    return None
                # Supported minor versions fit in one digit, even with zero padding.
                version = re.fullmatch(r"1\.0*([0-9])", record["protocol_version"])
                if version is None or (wire_minor := int(version[1])) > 5:
                    raise UnsupportedProviderFormat("Unknown Kimi Code wire version")
                continue
            if kind == "forked" and forked:
                time = _event_time(record.get("time"))
                valid = time is not None and record.get("agentId", agent_id) == agent_id
                # Even a malformed marker ends the copy: counting the copied
                # history again is worse than missing a damaged marker's time.
                segment = _Segment(
                    event_count=segment.event_count + valid,
                    forked_at=time if valid else None,
                )
                import_copy = False
                if not valid:
                    segment.rows.malformed_records += 1
                continue
            if import_copy and _imported_record(kind, record):
                continue
            import_copy = False
            _read_record(segment, conversation_id, agent_id, kind, record)
    except ProviderFileTypeError:
        result.malformed_records += segment.rows.malformed_records + 1
        return None
    except OSError:
        raise ValueError("Could not read Kimi Code wire log") from None

    rows = segment.rows
    result.malformed_records += rows.malformed_records
    if segment.event_count <= 1:
        return None
    for name in ("turns", "model_calls", "tool_calls", "compaction_events"):
        getattr(result, name).extend(getattr(rows, name))
    active, started, ended = segment.active, segment.started, segment.ended
    if started is None:
        started = ended = segment.forked_at
    if active is not None and active["status"] == "in-progress":
        finish_turn(active, ended, "in-progress")
    counts, turns = segment.counts, segment.turns
    conversation = {
        "id": conversation_id,
        "provider": "kimi",
        "external_id": external_id,
        "started_at": iso(started),
        "ended_at": iso(ended),
        "duration_seconds": (ended - started).total_seconds()
        if started and ended
        else None,
        "source": f"wire-jsonl-1.{wire_minor}",
        "models": sorted(segment.models),
        "iterations": len(turns),
        "model_calls": counts["model"],
        "tool_calls": counts["tool"],
        "compactions": counts["compaction"],
        "event_count": segment.event_count,
        **segment.totals,
    }
    conversation["content_hash"] = digest_records(
        (conversation, list(turns.values()), segment.digest)
    )
    status = next(reversed(turns.values()))["status"] if turns else "unknown"
    return conversation, status


def _read_record(
    segment: _Segment,
    conversation_id: str,
    agent_id: str,
    kind: str,
    record: dict[str, Any],
) -> None:
    """Add one Kimi Code record, other than metadata or a fork marker, to a wire."""
    rows, counts, turns = segment.rows, segment.counts, segment.turns
    time = _event_time(record.get("time"))
    if time is None or record.get("agentId", agent_id) != agent_id:
        rows.malformed_records += 1
        return
    segment.event_count += 1
    segment.started = min(segment.started or time, time)
    segment.ended = max(segment.ended or time, time)
    active = segment.active

    if kind == "turn.prompt":
        turn_key = _turn_id(record.get("turnId"))
        if turn_key is None or turn_key in turns:
            rows.malformed_records += 1
            return
        if active is not None and active["ended_at"] is None:
            finish_turn(active, time, "aborted")
        segment.active = new_turn(conversation_id, turn_key, time)
        turns[turn_key] = segment.active
        rows.turns.append(segment.active)
    elif kind in ("turn.ended", "turn.step.interrupted"):
        turn = turns.get(_turn_id(record.get("turnId")) or "")
        if turn is None:
            rows.malformed_records += 1
            return
        if kind == "turn.step.interrupted":
            if active is turn:
                finish_turn(turn, time, "aborted")
            return
        turn["ended_at"] = None
        status = "completed" if record.get("reason") == "completed" else "aborted"
        finish_turn(turn, time, status)
        duration = record.get("durationMs")
        if _nonnegative_number(duration):
            turn["duration_ms"] = counter(duration)
        if active is turn:
            segment.active = None
    elif kind == "usage.record":
        scope = record.get("usageScope")
        if scope not in (None, "turn", "session", "prediction"):
            return
        usage = mapping(record.get("usage"))
        model = _wire_label(record.get("model"), 255)
        models = segment.models
        if (
            model is None
            or (model not in models and len(models) >= MAX_MODELS_PER_CONVERSATION)
            or not _valid_usage(usage)
        ):
            rows.malformed_records += 1
            return
        value = tokens(
            uncached=usage["inputOther"],
            cached=usage.get("inputCacheRead"),
            cache_write=usage.get("inputCacheCreation"),
            visible=usage["output"],
        )
        models.add(model)
        add_tokens(segment.totals, value)
        turn = active if scope == "turn" else None
        if turn is not None:
            turn["model_calls"] += 1
            add_tokens(turn, value)
        counts["model"] += 1
        row = _event_row(conversation_id, turn, time, "model", counts["model"])
        row.update(model=model, **value)
        rows.model_calls.append(row)
        segment.digest.append(row)
    elif kind == "context.append_loop_event":
        event = mapping(record.get("event"))
        event_turn = _turn_id(event.get("turnId"))
        turn = active if event_turn is None or turns.get(event_turn) is active else None
        if event.get("type") == "tool.call":
            tool = _wire_label(event.get("name"), 512)
            if tool is None:
                rows.malformed_records += 1
                return
            if turn is not None:
                turn["tool_calls"] += 1
            counts["tool"] += 1
            row = _event_row(conversation_id, turn, time, "tool", counts["tool"])
            row.update(tool_name=tool, outer_tool_name=tool)
            rows.tool_calls.append(row)
            segment.digest.append(row)
        elif event.get("type") == "step.end" and turn is not None:
            latency = event.get("llmFirstTokenLatencyMs")
            if turn["time_to_first_token_ms"] is None and _nonnegative_number(latency):
                turn["time_to_first_token_ms"] = counter(latency)
    elif kind == "full_compaction.complete":
        counts["compaction"] += 1
        row = _event_row(
            conversation_id, active, time, "compaction", counts["compaction"]
        )
        rows.compaction_events.append(row)
        segment.digest.append(row)


def _valid_usage(usage: dict[str, Any]) -> bool:
    return all(
        _nonnegative_number(value)
        for value in (
            usage.get("inputOther"),
            usage.get("output"),
            usage.get("inputCacheRead", 0),
            usage.get("inputCacheCreation", 0),
        )
    )


def _nonnegative_number(value: object) -> TypeGuard[int | float]:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and 0 <= value < float("inf")
    )


def _event_row(
    conversation_id: str,
    turn: dict[str, Any] | None,
    time: datetime,
    kind: str,
    sequence: int,
) -> dict[str, Any]:
    return {
        "id": f"{conversation_id}:{kind}:{sequence}",
        "conversation_id": conversation_id,
        "turn_id": turn["id"] if turn else None,
        "sequence": sequence,
        "timestamp": iso(time),
    }
