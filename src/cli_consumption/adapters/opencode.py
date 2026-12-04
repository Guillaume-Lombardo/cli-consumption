from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cli_consumption.adapters._shared import (
    MAX_PROVIDER_SQLITE_FIELD_BYTES,
    ProviderFileTypeError,
    ProviderInputBudget,
    ensure_provider_sqlite_fields,
    glob_provider_files,
    open_provider_sqlite,
)
from cli_consumption.adapters._shared import (
    add_tokens as _add_tokens,
)
from cli_consumption.adapters._shared import (
    basic_label as _label,
)
from cli_consumption.adapters._shared import (
    bounded_sum as _sum,
)
from cli_consumption.adapters._shared import (
    counter as _counter,
)
from cli_consumption.adapters._shared import (
    mapping as _mapping,
)
from cli_consumption.adapters._shared import (
    project as _project,
)
from cli_consumption.adapters._shared import (
    sqlite_columns as _columns,
)
from cli_consumption.adapters.base import UnsupportedProviderFormat
from cli_consumption.copy_rank import snapshot_copy_rank
from cli_consumption.models import (
    Snapshot,
    ToolOutcome,
    ToolOutcomeSource,
    empty_tokens,
    merge_tool_outcome,
)

_ESCAPED_MESSAGE_ID = re.compile(r"msg_(?:[A-Za-z0-9_.:/+-]|%[0-9A-Fa-f]{2})+")
_TOKEN_KEYS = ("input", "output", "reasoning", "total")
_CACHE_TOKEN_KEYS = ("read", "write")
DATABASE_MARKERS = ("opencode.db", "opencode-?*.db")
_USAGE_EVENT_TYPE = "session.usage.recorded.1"


@dataclass(slots=True)
class _Part:
    external_id: str
    kind: str
    created_at: datetime | None
    updated_at: datetime | None
    data: dict[str, Any]
    outcome: ToolOutcome | None = None
    outcome_source: ToolOutcomeSource = "sqlite-v1"
    conflicting_call_ids: frozenset[str] = frozenset()


@dataclass(slots=True)
class _Message:
    external_id: str
    kind: str
    sequence: int
    created_at: datetime | None
    updated_at: datetime | None
    data: dict[str, Any]
    parts: list[_Part]
    projection_id: str | None = None


@dataclass(slots=True)
class _Tool:
    name: str
    timestamp: datetime | None
    outcome: ToolOutcome | None
    source: ToolOutcomeSource
    identity: str


@dataclass(slots=True)
class _RepeatedKey:
    ids: set[str] = field(default_factory=set)
    tool: bool = False


class _ToolProjectionObject(dict[str, Any]):
    def __init__(
        self, values: dict[str, Any], repeated: dict[str, _RepeatedKey]
    ) -> None:
        super().__init__(values)
        self.repeated = repeated


@dataclass(slots=True)
class _Conversation:
    machine: str
    external_id: str
    directory: str | None
    created_at: datetime | None
    updated_at: datetime | None
    messages: list[_Message]
    event_usage: list[tuple[datetime | None, dict[str, int]]]
    digest: str
    version_two: bool
    equivalent_outcomes: list[tuple[str | None, str | None]] | None = None

    @property
    def event_count(self) -> int:
        return len(self.messages) + len(self.event_usage)


def _databases(home: Path) -> Iterator[Path]:
    for marker in DATABASE_MARKERS:
        yield from glob_provider_files(home, marker)


def validate_database_override(path: Path) -> None:
    """Check that the configured file is a readable OpenCode SQLite store."""
    with open_provider_sqlite(path, ProviderInputBudget()) as connection:
        connection.row_factory = sqlite3.Row
        if not any(
            {"id", "time_created", "time_updated"} <= _columns(connection, table)
            for table in ("session_v2", "session")
        ):
            raise UnsupportedProviderFormat("Unsupported OpenCode database schema")


class OpenCodeAdapter:
    """Read metadata from OpenCode 1.x and 2.x SQLite stores."""

    name = "opencode"

    def _source_databases(
        self, source: Path, budget: ProviderInputBudget
    ) -> list[Path]:
        databases = budget.sorted_paths(_databases(source))
        if not databases:
            raise ValueError("Missing OpenCode database")
        return databases

    def collect(
        self,
        sources: list[tuple[str, Path]],
        project_mappings: list[tuple[str, str]] | None = None,
    ) -> Snapshot:
        budget = ProviderInputBudget()
        mappings = project_mappings or []
        selected: dict[str, _Conversation] = {}
        duplicates = malformed = 0
        read_error: OSError | ValueError | None = None
        readable = False
        databases = (
            (machine, database)
            for machine, source in sources
            for database in self._source_databases(source, budget)
        )
        for machine, database in databases:
            try:
                conversations, invalid = _read_database(database, machine, budget)
            except ProviderFileTypeError:
                malformed += 1
                continue
            except (OSError, ValueError) as error:
                # Another channel may still contain readable sessions.
                read_error = read_error or error
                malformed += 1
                continue
            readable = True
            malformed += invalid
            for candidate in conversations:
                previous = selected.get(candidate.external_id)
                if previous is None:
                    selected[candidate.external_id] = candidate
                    continue
                duplicates += 1
                if self._prefer_copy(candidate, previous, mappings):
                    selected[candidate.external_id] = candidate

        if not readable and read_error is not None:
            raise read_error

        snapshot = Snapshot(
            provider=self.name,
            duplicate_conversations=duplicates,
            malformed_records=malformed,
        )
        for conversation in sorted(
            selected.values(), key=lambda item: item.external_id
        ):
            self._normalize(snapshot, conversation, mappings)
        return snapshot

    def _prefer_copy(
        self,
        candidate: _Conversation,
        previous: _Conversation,
        mappings: list[tuple[str, str]],
    ) -> bool:
        if candidate.event_count != previous.event_count:
            return candidate.event_count > previous.event_count
        incoming, stored = Snapshot(provider=self.name), Snapshot(provider=self.name)
        self._normalize(incoming, candidate, mappings)
        self._normalize(stored, previous, mappings)
        incoming_rank, stored_rank = (
            snapshot_copy_rank(incoming),
            snapshot_copy_rank(stored),
        )
        if (
            incoming_rank == stored_rank
            and candidate.version_two
            and previous.version_two
        ):
            previous.equivalent_outcomes = [
                merge_tool_outcome(
                    (old["outcome"], old["outcome_source"]),
                    (new["outcome"], new["outcome_source"]),
                )
                for old, new in zip(stored.tool_calls, incoming.tool_calls, strict=True)
            ]
        return incoming_rank > stored_rank

    def _normalize(
        self,
        snapshot: Snapshot,
        source: _Conversation,
        mappings: list[tuple[str, str]],
    ) -> None:
        conversation_id = f"opencode:{source.external_id}"
        turns: dict[str, dict[str, Any]] = {}
        turn_models: dict[str, set[str]] = {}
        active: str | None = None
        effective_model: str | None = None
        calls: list[tuple[str | None, datetime | None, str, dict[str, int]]] = []
        tools: list[tuple[str | None, str, _Tool]] = []
        tool_digest = (
            hashlib.sha256(source.digest.encode()) if source.version_two else None
        )
        compactions: list[tuple[str | None, datetime | None]] = []
        timestamps = [source.created_at]

        for message in source.messages:
            timestamp = message.created_at or _timestamp(
                _mapping(message.data.get("time")).get("created")
            )
            completed_at = _timestamp(
                _mapping(message.data.get("time")).get("completed")
            )
            finished = message.kind == "assistant" and _label(
                message.data.get("finish"), 255
            )
            if (
                finished
                and completed_at is None
                and message.updated_at is not None
                and (timestamp is None or message.updated_at >= timestamp)
            ):
                completed_at = message.updated_at
            if tool_digest is not None:
                # Row updates caused solely by tool state can leave the
                # normalized timeline unchanged.
                tool_digest.update(repr((message.external_id, completed_at)).encode())
            timestamps.extend((timestamp, completed_at))
            for part in message.parts:
                timestamps.extend((part.created_at, part.updated_at))

            usage = message.data.get("tokens")
            if message.kind == "compaction":
                compactions.append((active, timestamp))
            compaction_call = (
                source.version_two
                and message.kind == "compaction"
                and message.data.get("status") in ("completed", "failed")
                and isinstance(usage, dict)
            )
            if message.kind == "user":
                if active is not None:
                    _finish_turn(turns[active], timestamp)
                active = message.external_id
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
            elif message.kind == "model-switched":
                effective_model = _model(message.data.get("model"))
            elif message.kind == "assistant" or compaction_call:
                model = _message_model(message.data) or effective_model or "unknown"
                if message.kind == "assistant" and model != "unknown":
                    effective_model = model
                tokens = _usage(usage)
                calls.append((active, timestamp, model, tokens))
                turn = turns.get(active or "")
                if turn:
                    turn["model_calls"] += 1
                    turn_models[active or ""].add(model)
                    _add_tokens(turn, tokens)
                if turn and message.kind == "assistant":
                    turn["ended_at"] = (
                        _iso(completed_at or timestamp) or turn["ended_at"]
                    )
                    if isinstance(message.data.get("error"), dict):
                        turn["status"] = "aborted"
                    elif (completed_at is not None or finished) and turn[
                        "status"
                    ] != "aborted":
                        turn["status"] = "completed"

            for part in message.parts:
                if part.kind == "compaction":
                    compactions.append((active, part.created_at or timestamp))
            tools.extend(
                (active, message.external_id, tool)
                for tool in _message_tools(message, timestamp)
            )

        ended_at = max(
            (value for value in timestamps if value is not None), default=None
        )
        if active is not None:
            _finish_turn(turns[active], ended_at or source.updated_at)

        for timestamp, tokens in source.event_usage:
            # Title and generate have no projected message, model or turn reference.
            calls.append((None, timestamp, "unknown", tokens))
            timestamps.append(timestamp)
            if timestamp is not None and (ended_at is None or timestamp > ended_at):
                ended_at = timestamp

        totals = empty_tokens()
        models: set[str] = set()
        for sequence, (turn_key, timestamp, model, tokens) in enumerate(calls, 1):
            models.add(model)
            _add_tokens(totals, tokens)
            turn = turns.get(turn_key or "")
            snapshot.model_calls.append(
                {
                    "id": f"{conversation_id}:model:{sequence}",
                    "conversation_id": conversation_id,
                    "turn_id": turn["id"] if turn else None,
                    "sequence": sequence,
                    "timestamp": _iso(timestamp),
                    "model": model,
                    **tokens,
                }
            )

        for sequence, (turn_key, message_id, tool) in enumerate(tools, 1):
            if tool_digest is not None:
                # Only the conversation digest retains the ordered identities.
                # Exclude outcomes so the same invocation can fill missing evidence.
                tool_digest.update(
                    repr(
                        (turn_key, message_id, tool.identity, tool.name, tool.timestamp)
                    ).encode()
                )
            outcome, outcome_source = (
                source.equivalent_outcomes[sequence - 1]
                if source.equivalent_outcomes is not None
                else (tool.outcome, tool.source)
            )
            turn = turns.get(turn_key or "")
            if turn:
                turn["tool_calls"] += 1
            snapshot.tool_calls.append(
                {
                    "id": f"{conversation_id}:tool:{sequence}",
                    "conversation_id": conversation_id,
                    "turn_id": turn["id"] if turn else None,
                    "sequence": sequence,
                    "timestamp": _iso(tool.timestamp),
                    "tool_name": tool.name,
                    "outer_tool_name": tool.name,
                    "outcome": outcome,
                    "outcome_source": outcome_source,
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
            observed = turn_models[key]
            snapshot.turn_settings.append(
                {
                    "id": f"{conversation_id}:settings:{key}",
                    "conversation_id": conversation_id,
                    "turn_id": turn["id"],
                    "model": next(iter(observed)) if len(observed) == 1 else None,
                    "effort": None,
                    "collaboration_mode": None,
                    "service_tier": None,
                    "context_window_tokens": None,
                }
            )

        started_at = source.created_at or min(
            (value for value in timestamps if value is not None), default=None
        )
        ended_at = ended_at or source.updated_at
        project, project_source = _project(source.directory, mappings)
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
                    max(0.0, (ended_at - started_at).total_seconds())
                    if started_at and ended_at
                    else None
                ),
                "source": "local-sqlite-v2",
                "models": sorted(models),
                "iterations": len(turns),
                "model_calls": len(calls),
                "tool_calls": len(tools),
                "compactions": len(compactions),
                "event_count": source.event_count,
                "content_hash": (
                    tool_digest.hexdigest()
                    if tool_digest is not None
                    else source.digest
                ),
                **totals,
            }
        )


class OpenCodeDatabaseAdapter(OpenCodeAdapter):
    """Use a single configured database file, regardless of its filename."""

    def _source_databases(
        self, source: Path, budget: ProviderInputBudget
    ) -> list[Path]:
        return [budget.candidate(source)]


def _read_database(
    path: Path, machine: str, budget: ProviderInputBudget
) -> tuple[list[_Conversation], int]:
    try:
        with open_provider_sqlite(path, budget) as connection:
            connection.row_factory = sqlite3.Row
            v2_columns = _columns(connection, "session_v2")
            v1_columns = _columns(connection, "session")
            conversations: list[_Conversation] = []
            malformed = 0
            if v2_columns:
                conversations, malformed = _read_sessions(
                    connection, path, machine, budget, "session_v2", v2_columns
                )
            if not v2_columns or (
                "id" in v1_columns
                and connection.execute(
                    "SELECT 1 FROM session WHERE NOT EXISTS "
                    "(SELECT 1 FROM session_v2 WHERE session_v2.id = session.id) "
                    "LIMIT 1"
                ).fetchone()
            ):
                legacy, invalid = _read_sessions(
                    connection,
                    path,
                    machine,
                    budget,
                    "session",
                    v1_columns,
                    exclude_v2=bool(v2_columns),
                )
                conversations.extend(legacy)
                malformed += invalid
            return conversations, malformed
    except sqlite3.DatabaseError:
        raise ValueError(f"Could not read OpenCode database: {path}") from None


def _read_sessions(
    connection: sqlite3.Connection,
    path: Path,
    machine: str,
    budget: ProviderInputBudget,
    table: str,
    session_columns: set[str],
    *,
    exclude_v2: bool = False,
) -> tuple[list[_Conversation], int]:
    unsupported = f"Unsupported OpenCode database schema: {path}"
    if not {"id", "time_created", "time_updated"} <= session_columns:
        raise UnsupportedProviderFormat(unsupported)

    version_two = table == "session_v2"
    usage_events = version_two and {
        "id",
        "aggregate_id",
        "seq",
        "created",
        "type",
        "data",
    } <= _columns(connection, "event")
    message_columns = _columns(connection, "message")
    part_columns = set() if version_two else _columns(connection, "part")
    required_message = {"id", "session_id", "time_created", "time_updated", "data"}
    legacy_messages = not version_two and bool(message_columns or part_columns)
    recover_compactions = (
        version_two
        and required_message <= message_columns
        and "id" in _columns(connection, "session")
    )
    if legacy_messages:
        if (
            not required_message <= message_columns
            or not (required_message | {"message_id"}) <= part_columns
        ):
            raise UnsupportedProviderFormat(unsupported)
    else:
        required_projection = {
            "id",
            "session_id",
            "type",
            "seq",
            "time_created",
            "time_updated",
            "data",
        }
        if not required_projection <= _columns(connection, "session_message"):
            raise UnsupportedProviderFormat(unsupported)
        ensure_provider_sqlite_fields(connection, [("session_message", "data")])

    part_rows = _columns(connection, "session_part") if version_two else set()
    if part_rows:
        if (
            not {"message_id", "session_id", "ordinal", "type", "time_created", "data"}
            <= part_rows
        ):
            raise UnsupportedProviderFormat(unsupported)
        ensure_provider_sqlite_fields(connection, [("session_part", "data")])

    directory = "directory" if "directory" in session_columns else "NULL"
    fork = (
        "fork_session_id IS NOT NULL"
        if version_two and "fork_session_id" in session_columns
        else "0"
    )
    where = (
        "WHERE NOT EXISTS (SELECT 1 FROM session_v2 WHERE session_v2.id = session.id)"
        if exclude_v2
        else ""
    )
    rows = budget.rows(
        connection.execute(
            f"SELECT id, {directory} AS directory, time_created, time_updated, "
            f"{fork} AS is_fork FROM {table} {where} ORDER BY id"
        )
    )
    conversations: list[_Conversation] = []
    malformed = 0
    for row in rows:
        external_id = _label(row["id"], 500)
        if not external_id:
            malformed += 1
            continue
        created_at = _timestamp(row["time_created"])
        digest = hashlib.sha256()
        if legacy_messages:
            messages, invalid = _read_current_messages(
                connection, row["id"], budget, digest
            )
        else:
            messages, invalid = _read_projection_messages(
                connection,
                row["id"],
                budget,
                digest,
                version_two=version_two,
                fork_created_at=created_at if row["is_fork"] else None,
                part_columns=part_rows,
            )
            if recover_compactions:
                _recover_v1_compaction_usage(
                    connection, row["id"], budget, digest, messages
                )
        event_usage = []
        if usage_events:
            event_usage, invalid_events = _read_event_usage(
                connection, row["id"], budget, digest
            )
            invalid += invalid_events
        malformed += invalid
        conversations.append(
            _Conversation(
                machine=machine,
                external_id=external_id,
                directory=row["directory"]
                if isinstance(row["directory"], str)
                else None,
                created_at=created_at,
                updated_at=_timestamp(row["time_updated"]),
                messages=messages,
                event_usage=event_usage,
                digest=digest.hexdigest(),
                version_two=version_two,
            )
        )
    return conversations, malformed


def _read_event_usage(
    connection: sqlite3.Connection,
    session_id: object,
    budget: ProviderInputBudget,
    digest: Any,
) -> tuple[list[tuple[datetime | None, dict[str, int]]], int]:
    rows = budget.rows(
        connection.execute(
            "SELECT CASE WHEN typeof(created) = 'integer' THEN created END AS created, "
            "CASE WHEN length(CAST(data AS BLOB)) <= ? "
            "THEN CAST(data AS BLOB) END AS data FROM event "
            "WHERE aggregate_id = ? AND type = ? ORDER BY seq, id",
            (MAX_PROVIDER_SQLITE_FIELD_BYTES, session_id, _USAGE_EVENT_TYPE),
        )
    )
    usage = []
    malformed = 0
    for row in rows:
        data = _json_object(budget.json_field(row["data"]))
        if data is None or data.get("sessionID") != session_id:
            malformed += 1
            continue
        # Compaction already has its own message and recovery path.
        if data.get("source") not in ("title", "generate"):
            continue
        tokens = _mapping(data.get("tokens"))
        if not _has_numeric_token_counter(tokens):
            malformed += 1
            continue
        created = row["created"]
        timestamp = (
            _timestamp(created) if type(created) is int and created > 0 else None
        )
        normalized = _usage(tokens)
        digest.update(repr((_iso(timestamp), normalized)).encode())
        usage.append((timestamp, normalized))
    return usage, malformed


def _recover_v1_compaction_usage(
    connection: sqlite3.Connection,
    session_id: object,
    budget: ProviderInputBudget,
    digest: Any,
    messages: list[_Message],
) -> None:
    # Migration gives the v2 compaction the ID of the v1 user message
    # referenced by the summary assistant's parentID.
    pending = {
        message.external_id: message
        for message in messages
        if message.kind == "compaction"
        and message.data.get("status") == "completed"
        and "tokens" not in message.data
    }
    if not pending:
        return
    existing_ids = {message.external_id for message in messages}
    # SQLite masks oversized fields before returning recovery rows to Python.
    rows = budget.rows(
        connection.execute(
            "SELECT id, "
            "CASE WHEN length(CAST(data AS BLOB)) <= ? THEN data END AS data "
            "FROM message WHERE session_id = ? "
            "AND EXISTS (SELECT 1 FROM session WHERE id = ?) ORDER BY time_created, id",
            (MAX_PROVIDER_SQLITE_FIELD_BYTES, session_id, session_id),
        )
    )
    for row in rows:
        summary = _json_object(budget.json_field(row["data"]))
        if (
            summary is None
            or summary.get("role") != "assistant"
            or summary.get("summary") is not True
        ):
            continue
        parent_id = _v2_message_id(summary.get("parentID")) or ""
        target = pending.get(parent_id)
        if target is None:
            continue
        if _v2_message_id(row["id"]) not in existing_ids:
            tokens = _mapping(summary.get("tokens"))
            if (
                isinstance(summary.get("error"), dict)
                or _timestamp(_mapping(summary.get("time")).get("completed")) is None
                or not _has_numeric_token_counter(tokens)
            ):
                continue
            recovered = _v2_message_metadata(
                "compaction",
                {
                    "tokens": tokens,
                    "model": {
                        "providerID": summary.get("providerID"),
                        "id": summary.get("modelID"),
                    },
                },
            )
            target.data["tokens"] = recovered["tokens"]
            if _message_model(recovered):
                target.data["model"] = recovered["model"]
            digest.update(json.dumps(recovered, sort_keys=True).encode())
        del pending[parent_id]
        if not pending:
            break


def _read_current_messages(
    connection: sqlite3.Connection,
    session_id: object,
    budget: ProviderInputBudget,
    digest: Any,
) -> tuple[list[_Message], int]:
    ensure_provider_sqlite_fields(
        connection,
        [("message", "data"), ("part", "data")],
        where_equals=("session_id", session_id),
    )
    message_rows = budget.rows(
        connection.execute(
            "SELECT id, time_created, time_updated, data "
            "FROM message WHERE session_id = ? ORDER BY time_created, id",
            (session_id,),
        )
    )
    messages: list[_Message] = []
    messages_by_id: dict[str, _Message] = {}
    malformed = 0
    for sequence, row in enumerate(message_rows, 1):
        budget.json_field(row["data"])
        digest.update(str(tuple(row)).encode())
        message_id = _label(row["id"], 512)
        data = _json_object(row["data"])
        kind = _label(data.get("role"), 64) if data is not None else None
        if not message_id or data is None or kind not in {"user", "assistant"}:
            malformed += 1
            continue
        message = _Message(
            message_id,
            kind,
            sequence,
            _timestamp(row["time_created"]),
            _timestamp(row["time_updated"]),
            data,
            [],
        )
        messages.append(message)
        messages_by_id[message_id] = message

    part_rows = budget.rows(
        connection.execute(
            "SELECT id, message_id, time_created, time_updated, data "
            "FROM part WHERE session_id = ? ORDER BY message_id, id",
            (session_id,),
        )
    )
    for row in part_rows:
        budget.json_field(row["data"])
        digest.update(str(tuple(row)).encode())
        part_id = _label(row["id"], 512)
        message_id = _label(row["message_id"], 512)
        data = _json_object(row["data"])
        kind = _label(data.get("type"), 64) if data is not None else None
        message = messages_by_id.get(message_id or "")
        if not part_id or not message_id or data is None or not kind or message is None:
            malformed += 1
            continue
        message.parts.append(
            _Part(
                part_id,
                kind,
                _timestamp(row["time_created"]),
                _timestamp(row["time_updated"]),
                data,
            )
        )
    return messages, malformed


def _read_projection_messages(
    connection: sqlite3.Connection,
    session_id: object,
    budget: ProviderInputBudget,
    digest: Any,
    *,
    version_two: bool,
    fork_created_at: datetime | None,
    part_columns: set[str],
) -> tuple[list[_Message], int]:
    rows = budget.rows(
        connection.execute(
            "SELECT id, type, seq, time_created, time_updated, data "
            "FROM session_message WHERE session_id = ? ORDER BY seq, id",
            (session_id,),
        )
    )
    messages: list[_Message] = []
    malformed = 0
    for row in rows:
        created_at = _timestamp(row["time_created"])
        if fork_created_at and created_at and created_at < fork_created_at:
            continue
        budget.json_field(row["data"])
        if not version_two:
            digest.update(str(tuple(row)).encode())
        message_id = (
            _v2_message_id(row["id"]) if version_two else _label(row["id"], 512)
        )
        kind = _label(row["type"], 64)
        data = _json_object(row["data"], track_tool_keys=version_two)
        if not message_id or not kind or data is None:
            malformed += 1
            continue
        messages.append(
            _Message(
                message_id,
                kind,
                _counter(row["seq"]),
                created_at,
                _timestamp(row["time_updated"]),
                _v2_message_metadata(kind, data) if version_two else data,
                _projection_parts(message_id, data, version_two=version_two)
                if not version_two or kind == "assistant"
                else [],
                row["id"] if version_two else None,
            )
        )
    if part_columns:
        malformed += _read_v2_part_rows(
            connection, session_id, budget, messages, part_columns
        )
    if version_two:
        for message in messages:
            # Keep the existing copy tie-break limited to normalized metadata.
            digest.update(
                repr(
                    (
                        message.external_id,
                        message.kind,
                        message.sequence,
                        message.created_at,
                        message.data,
                    )
                ).encode()
            )
    return messages, malformed


def _read_v2_part_rows(
    connection: sqlite3.Connection,
    session_id: object,
    budget: ProviderInputBudget,
    messages: list[_Message],
    columns: set[str],
) -> int:
    call_id = "call_id" if "call_id" in columns else "NULL"
    updated = "time_updated" if "time_updated" in columns else "NULL"
    rows = budget.rows(
        connection.execute(
            f"SELECT message_id, ordinal, {call_id} AS call_id, time_created, "
            f"{updated} AS time_updated, data FROM session_part "
            "WHERE session_id = ? AND type = 'tool' ORDER BY message_id, ordinal",
            (session_id,),
        )
    )
    by_id = {
        message.projection_id: message
        for message in messages
        if message.kind == "assistant"
    }
    malformed = 0
    for row in rows:
        message = by_id.get(row["message_id"])
        if message is None:  # Includes parts of skipped fork history.
            continue
        budget.json_field(row["data"])
        data = _json_object(row["data"], track_tool_keys=True)
        part = _v2_tool_part(data or {}, "sqlite-v2-part", row["call_id"])
        if part.data["name"]:
            part.created_at = part.created_at or _timestamp(row["time_created"])
            part.updated_at = part.updated_at or _timestamp(row["time_updated"])
        else:
            malformed += 1
        message.parts.append(part)
    return malformed


def _v2_message_id(value: object) -> str | None:
    if (
        isinstance(value, str)
        and len(value) <= 512
        and "%" in value
        and _ESCAPED_MESSAGE_ID.fullmatch(value)
    ):
        # Some event-derived message IDs contain percent escapes. Keep them stable
        # without storing the escaped value in the normalized identifier.
        return "opencode-escaped:" + hashlib.sha256(value.encode()).hexdigest()
    return _label(value, 512)


def _v2_message_metadata(kind: str, data: dict[str, Any]) -> dict[str, Any]:
    time = _mapping(data.get("time"))
    metadata: dict[str, Any] = {
        "time": {
            "created": _iso(_timestamp(time.get("created"))),
            "completed": _iso(_timestamp(time.get("completed"))),
        }
    }
    if kind in {"assistant", "compaction", "model-switched"}:
        model = _mapping(data.get("model"))
        metadata["model"] = {
            "providerID": _label(model.get("providerID"), 127),
            "id": _label(model.get("id"), 127),
        }
    if kind in {"assistant", "compaction"} and isinstance(
        tokens := data.get("tokens"), dict
    ):
        cache = _mapping(tokens.get("cache"))
        metadata["tokens"] = {
            **{key: _counter(tokens.get(key)) for key in _TOKEN_KEYS},
            "cache": {key: _counter(cache.get(key)) for key in _CACHE_TOKEN_KEYS},
        }
    if kind == "assistant":
        metadata["finish"] = _label(data.get("finish"), 255)
        if isinstance(data.get("error"), dict):
            metadata["error"] = {}
    if kind == "compaction":
        metadata["status"] = _label(data.get("status"), 64)
    return metadata


def _v2_tool_part(
    data: dict[str, Any], source: ToolOutcomeSource, call_id: object = None
) -> _Part:
    name = _label(_tool_field(data, "name"), 512)
    time = _mapping(_tool_field(data, "time"))
    column_id = _tool_id(call_id)
    embedded = _tool_field(data, "id")
    embedded_id = _tool_id(embedded)
    conflicts = set(embedded.ids) if isinstance(embedded, _RepeatedKey) else set()
    if column_id and embedded_id and embedded_id != column_id:
        conflicts.add(embedded_id)
    identity = column_id or embedded_id
    state = _tool_field(data, "state")
    status = _tool_field(_mapping(state), "status")
    kind = _tool_field(data, "type")
    outcome: ToolOutcome | None = None
    if not name or (
        source == "sqlite-v2-inline"
        and (isinstance(embedded, _RepeatedKey) or isinstance(kind, _RepeatedKey))
    ):
        # Ambiguous entries can invalidate evidence for an identified call.
        # They supply no invocation, projection coverage, or activity time.
        if identity:
            conflicts.add(identity)
        return _Part(
            "",
            "tool",
            None,
            None,
            {"name": None},
            outcome_source=source,
            conflicting_call_ids=frozenset(conflicts),
        )
    if identity:
        invalid = (
            bool(conflicts)
            or isinstance(embedded, _RepeatedKey)
            or (call_id is not None and not column_id)
            or ("type" in data and kind != "tool")
            or ("id" in data and not embedded_id)
            or isinstance(state, _RepeatedKey)
            or isinstance(status, _RepeatedKey)
        )
        if invalid:
            outcome = "unknown"
        elif status == "completed":
            outcome = "completed"
        elif status == "error":
            outcome = "failed"
    return _Part(
        identity,
        "tool",
        _timestamp(_tool_field(time, "created")),
        _timestamp(_tool_field(time, "completed")),
        {"name": name},
        outcome,
        source,
        frozenset(conflicts),
    )


def _tool_id(value: object) -> str:
    # Correlation keys can contain percent escapes. Do not normalize or expose them.
    return value if isinstance(value, str) and 0 < len(value) <= 512 else ""


def _message_tools(message: _Message, timestamp: datetime | None) -> list[_Tool]:
    tools: list[_Tool] = []
    seen: dict[str, _Tool] = {}
    ambiguous: set[str] = set()
    projections: dict[str, ToolOutcomeSource] = {}
    for part in message.parts:
        key = part.external_id
        source = part.outcome_source
        if source == "sqlite-v1":
            continue
        ambiguous.update(part.conflicting_call_ids)
        if not key:
            continue
        if projections.setdefault(key, source) != source:
            projections[key] = "sqlite-v2-both"
        if part.conflicting_call_ids:
            ambiguous.add(key)
    for part in message.parts:
        if part.kind != "tool":
            continue
        name = _label(part.data.get("tool") or part.data.get("name"), 512)
        if not name:
            continue
        key = part.external_id if part.outcome_source != "sqlite-v1" else ""
        outcome = "unknown" if key in ambiguous else part.outcome
        if key and (previous := seen.get(key)) is not None:
            if previous.outcome != outcome or previous.name != name:
                previous.outcome = "unknown"
            continue
        state_time = _mapping(_mapping(part.data.get("state")).get("time"))
        part_time = _mapping(part.data.get("time"))
        tool = _Tool(
            name,
            part.created_at
            or _timestamp(part_time.get("created") or part_time.get("start"))
            or _timestamp(state_time.get("start"))
            or timestamp,
            outcome,
            projections.get(key, part.outcome_source),
            key,
        )
        tools.append(tool)
        if key:
            seen[key] = tool
    return tools


def _projection_parts(
    message_id: str, data: dict[str, Any], *, version_two: bool
) -> list[_Part]:
    content = data.get("content")
    if not isinstance(content, list):
        return []
    result: list[_Part] = []
    for sequence, value in enumerate(content, 1):
        if not isinstance(value, dict):
            continue
        if version_two:
            kind = _tool_field(value, "type")
            if kind == "tool" or (isinstance(kind, _RepeatedKey) and kind.tool):
                result.append(_v2_tool_part(value, "sqlite-v2-inline"))
            continue
        kind = _label(value.get("type"), 64)
        if not kind:
            continue
        part_time = _mapping(value.get("time"))
        result.append(
            _Part(
                _label(value.get("id"), 512) or f"{message_id}:part:{sequence}",
                kind,
                _timestamp(part_time.get("created") or part_time.get("start")),
                _timestamp(part_time.get("completed") or part_time.get("end")),
                value,
            )
        )
    return result


def _tool_field(data: dict[str, Any], key: str) -> Any:
    if isinstance(data, _ToolProjectionObject) and key in data.repeated:
        return data.repeated[key]
    return data.get(key)


def _track_tool_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    duplicates: dict[str, _RepeatedKey] = {}
    for key, value in pairs:
        if (
            key
            in {"completed", "created", "id", "name", "state", "status", "time", "type"}
            and key in result
        ):
            previous = result[key]
            repeated = duplicates.setdefault(key, _RepeatedKey())
            if key == "id":
                repeated.ids.update(filter(None, (_tool_id(previous), _tool_id(value))))
            elif key == "type":
                repeated.tool |= previous == "tool" or value == "tool"
        result[key] = value
    # Ordinary message metadata uses last-key precedence. Only tool-part
    # readers consult the duplicate evidence.
    return _ToolProjectionObject(result, duplicates) if duplicates else result


def _json_object(
    value: object, *, track_tool_keys: bool = False
) -> dict[str, Any] | None:
    if not isinstance(value, str | bytes | bytearray):
        return None
    try:
        parsed = json.loads(
            value, object_pairs_hook=_track_tool_keys if track_tool_keys else None
        )
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _has_numeric_token_counter(tokens: dict[str, Any]) -> bool:
    cache = _mapping(tokens.get("cache"))
    counters = [tokens.get(key) for key in _TOKEN_KEYS]
    counters.extend(cache.get(key) for key in _CACHE_TOKEN_KEYS)
    return any(
        (type(value) is int and value >= 0)
        or (type(value) is float and 0 <= value < math.inf)
        for value in counters
    )


def _usage(value: object) -> dict[str, int]:
    usage = _mapping(value)
    cache = _mapping(usage.get("cache"))
    uncached = _counter(usage.get("input"))
    cached = _counter(cache.get("read"))
    cache_write = _counter(cache.get("write"))
    visible = _counter(usage.get("output"))
    reasoning = _counter(usage.get("reasoning"))
    input_tokens = _sum(uncached, cached, cache_write)
    output_tokens = _sum(visible, reasoning)
    attributed = _sum(input_tokens, output_tokens)
    reported = _counter(usage.get("total"))
    total = max(attributed, reported)
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": cache_write,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": reasoning,
        "total_tokens": total,
        "uncached_input_tokens": uncached,
        "visible_output_tokens": visible,
        "unattributed_tokens": max(0, total - attributed),
    }


def _model(value: object) -> str | None:
    model = _mapping(value)
    provider = _label(model.get("providerID"), 127)
    identifier = _label(model.get("id") or model.get("modelID"), 127)
    if provider and identifier:
        return f"{provider}/{identifier}"
    return identifier


def _message_model(data: dict[str, Any]) -> str | None:
    return _model(data.get("model")) or _model(
        {
            "providerID": data.get("providerID"),
            "modelID": data.get("modelID"),
        }
    )


def _finish_turn(turn: dict[str, Any], fallback: datetime | None) -> None:
    turn["ended_at"] = turn["ended_at"] or _iso(fallback)
    start, end = _timestamp(turn["started_at"]), _timestamp(turn["ended_at"])
    if start and end:
        turn["duration_ms"] = max(0, int((end - start).total_seconds() * 1000))


def _timestamp(value: object) -> datetime | None:
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, int | float) and math.isfinite(value):
            return datetime.fromtimestamp(value / 1000, UTC)
        if isinstance(value, str) and value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return None
            return parsed.astimezone(UTC)
    except (OSError, OverflowError, ValueError):
        pass
    return None


def _iso(value: object) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None
