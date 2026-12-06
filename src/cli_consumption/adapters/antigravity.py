"""Read the Antigravity ACP SQLite trajectory format qualified with version 1.5.17."""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import chain
from pathlib import Path
from typing import Any, TypeAlias

from cli_consumption.adapters._shared import (
    ProviderFileDisappearedError,
    ProviderFileTypeError,
    ProviderInputBudget,
    add_tokens,
    digest_records,
    ensure_provider_sqlite_fields,
    finish_turn,
    iso,
    new_turn,
    open_provider_sqlite,
    sqlite_columns,
    tokens,
)
from cli_consumption.adapters.base import UnsupportedProviderFormat
from cli_consumption.copy_rank import snapshot_copy_rank
from cli_consumption.models import (
    MAX_BIGINT,
    MAX_INTEGER,
    MAX_MODELS_PER_CONVERSATION,
    Snapshot,
    ToolOutcome,
    empty_tokens,
)

_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_T3_PROFILE = re.compile(r"[0-9a-f]{64}")
_LABEL = re.compile(rb"[A-Za-z0-9][A-Za-z0-9_.:+-]*")
_USER_INPUT = 14
_PLANNER_RESPONSE = 15
_GENERIC_TOOL = 132
_DONE = 3
_ERROR = 7
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_PbValue: TypeAlias = int | memoryview

# Ordinary tables and metadata columns are the entire read surface.
_COLUMNS = {
    "trajectory_meta": {"cascade_id", "trajectory_type"},
    "steps": {"idx", "step_type", "status", "step_format", "metadata"},
    "gen_metadata": {"idx", "data"},
    "parent_references": {"idx"},
}


class _InvalidRecord(ValueError):
    """An invalid identity, row, or protobuf value."""


def _t3_profiles(home: Path) -> Iterator[Path]:
    try:
        with os.scandir(home) as entries:
            for entry in entries:
                if not _T3_PROFILE.fullmatch(entry.name):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    profile = Path(entry.path) / "antigravity-acp"
                    if not profile.is_symlink() and profile.is_dir():
                        yield profile
                except OSError:
                    continue
    except OSError:
        return


def _databases(home: Path) -> Iterator[Path]:
    # A store can be an individual profile or the T3 directory containing profiles.
    for root in chain((home,), _t3_profiles(home)):
        directory = root / "conversations"
        try:
            if directory.is_symlink():
                continue
            with os.scandir(directory) as entries:
                for entry in entries:
                    suffix = os.path.normcase(entry.name[-3:])
                    if suffix == ".db" and _UUID.fullmatch(entry.name[:-3]):
                        yield Path(entry.path)
        except OSError:
            continue


def has_antigravity_store(home: Path) -> bool:
    return next(_databases(home), None) is not None


@dataclass(frozen=True, slots=True)
class _Step:
    kind: int
    status: int
    created: datetime | None
    started: datetime | None
    completed: datetime | None
    tool: str | None


@dataclass(frozen=True, slots=True)
class _Call:
    planner_index: int
    model: str
    usage: dict[str, int]


class AntigravityAdapter:
    name = "antigravity"

    def collect(
        self,
        sources: list[tuple[str, Path]],
        project_mappings: list[tuple[str, str]] | None = None,
    ) -> Snapshot:
        # Workspace paths are outside this format's read surface.
        del project_mappings
        budget = ProviderInputBudget()
        snapshot = Snapshot(provider=self.name)
        selected: dict[str, Snapshot] = {}
        unsupported = False
        for machine, home in sources:
            for path in budget.sorted_paths(_databases(home)):
                try:
                    candidate = _read_database(path, machine, budget)
                except UnsupportedProviderFormat:
                    unsupported = True
                    snapshot.malformed_records += 1
                    continue
                except (
                    ProviderFileDisappearedError,
                    ProviderFileTypeError,
                    OSError,
                    sqlite3.DatabaseError,
                    _InvalidRecord,
                ):
                    snapshot.malformed_records += 1
                    continue
                if candidate is None:
                    continue
                snapshot.malformed_records += candidate.malformed_records
                if not candidate.conversations:
                    continue
                previous = selected.get(path.stem)
                if previous is not None:
                    snapshot.duplicate_conversations += 1
                    if snapshot_copy_rank(previous) >= snapshot_copy_rank(candidate):
                        continue
                selected[path.stem] = candidate
        if unsupported and not selected:
            raise UnsupportedProviderFormat("unsupported_antigravity_schema")
        for _, candidate in sorted(selected.items()):
            snapshot.conversations.extend(candidate.conversations)
            snapshot.turns.extend(candidate.turns)
            snapshot.model_calls.extend(candidate.model_calls)
            snapshot.tool_calls.extend(candidate.tool_calls)
        return snapshot


def _has_rowid_key(db: sqlite3.Connection, table: str) -> bool:
    primary_key = [
        (row["name"], row["type"].upper())
        for row in db.execute(f'PRAGMA table_info("{table}")')
        if row["pk"]
    ]
    # A DESC or WITHOUT ROWID primary key has a backing index. Only the
    # INTEGER PRIMARY KEY that aliases the physical row ID is qualified.
    return primary_key == [("idx", "INTEGER")] and not any(
        row["origin"] == "pk" for row in db.execute(f'PRAGMA index_list("{table}")')
    )


def _read_database(
    path: Path, machine: str, budget: ProviderInputBudget
) -> Snapshot | None:
    candidate = Snapshot(provider="antigravity")
    with open_provider_sqlite(path, budget) as db:
        db.row_factory = sqlite3.Row
        tables = {
            row["name"]
            for row in db.execute("PRAGMA table_list")
            if row["type"] == "table"
        }
        if any(
            table not in tables or not columns <= sqlite_columns(db, table)
            for table, columns in _COLUMNS.items()
        ) or not all(_has_rowid_key(db, table) for table in ("steps", "gen_metadata")):
            raise UnsupportedProviderFormat("unsupported_antigravity_schema")
        ensure_provider_sqlite_fields(
            db,
            (
                ("trajectory_meta", "cascade_id"),
                ("trajectory_meta", "trajectory_type"),
                ("steps", "step_type"),
                ("steps", "status"),
                ("steps", "step_format"),
                ("steps", "metadata"),
                ("gen_metadata", "data"),
            ),
            not_indexed=True,
        )
        identities = db.execute(
            "SELECT cascade_id, trajectory_type "
            "FROM trajectory_meta NOT INDEXED LIMIT 2"
        ).fetchall()
        if len(identities) != 1 or identities[0]["cascade_id"] != path.stem:
            raise _InvalidRecord("invalid_antigravity_identity")
        # A fork can contain the model calls of its parent. Only the qualified
        # cascade layout without a fork/prune reference is interpreted here.
        if (
            identities[0]["trajectory_type"] != 4
            or db.execute(
                "SELECT 1 FROM parent_references NOT INDEXED LIMIT 1"
            ).fetchone()
        ):
            return None

        steps: dict[int, _Step] = {}
        # Scan the rowid tables directly. Secondary indexes from an untrusted
        # database may disagree with the table. Sort only after projection.
        for idx, kind, status, fmt, metadata in budget.rows(
            db.execute(
                "SELECT idx, step_type, status, step_format, metadata "
                "FROM steps NOT INDEXED"
            )
        ):
            try:
                if not _valid_index(idx) or fmt != 0:
                    raise _InvalidRecord
                steps[idx] = _step(kind, status, budget.json_field(metadata))
            except _InvalidRecord:
                candidate.malformed_records += 1

        calls: dict[int, _Call] = {}
        for idx, data in budget.rows(
            db.execute("SELECT idx, data FROM gen_metadata NOT INDEXED")
        ):
            try:
                if not _valid_index(idx):
                    raise _InvalidRecord
                call = _model_call(budget.json_field(data), steps)
                if call is None:  # Injected action, with no model request.
                    continue
                calls[idx] = call
            except _InvalidRecord:
                candidate.malformed_records += 1

    if steps or calls:
        _normalize(candidate, machine, path.stem, steps, calls)
    return candidate


def _valid_index(value: object) -> bool:
    return isinstance(value, int) and 0 <= value <= MAX_INTEGER


def _varint(data: memoryview, pos: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if pos == len(data):
            raise _InvalidRecord
        byte = data[pos]
        pos += 1
        if shift == 63 and byte > 1:
            raise _InvalidRecord
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
    raise _InvalidRecord


def _fields(data: memoryview, selected: set[int]) -> Iterator[tuple[int, _PbValue]]:
    """Project protobuf field numbers without decoding or copying skipped fields."""
    pos = 0
    while pos < len(data):
        tag, pos = _varint(data, pos)
        number, wire = divmod(tag, 8)
        if not 0 < number < 2**29:
            raise _InvalidRecord
        if wire == 0:
            value, pos = _varint(data, pos)
            if number in selected:
                yield number, value
        elif wire in (1, 2, 5):
            if wire == 2:
                size, pos = _varint(data, pos)
            else:
                size = 8 if wire == 1 else 4
            end = pos + size
            if end > len(data):
                raise _InvalidRecord
            if number in selected:
                if wire != 2:
                    raise _InvalidRecord
                yield number, data[pos:end]
            pos = end
        else:
            raise _InvalidRecord


def _blob(value: object) -> memoryview:
    if isinstance(value, bytes):
        return memoryview(value)
    if isinstance(value, memoryview):
        return value
    raise _InvalidRecord


def _number(fields: dict[int, _PbValue], number: int) -> int:
    value = fields.get(number, 0)
    if not isinstance(value, int):
        raise _InvalidRecord
    return value


def _time(value: _PbValue | None) -> datetime | None:
    if value is None:
        return None
    fields = dict(_fields(_blob(value), {1, 2}))
    seconds = _number(fields, 1)
    if seconds >= 2**63:
        seconds -= 2**64  # google.protobuf.Timestamp seconds are signed.
    nanos = _number(fields, 2)
    if nanos >= 1_000_000_000:
        raise _InvalidRecord
    return _EPOCH + timedelta(seconds=seconds, microseconds=nanos // 1_000)


def _label(value: _PbValue | None, limit: int) -> str | None:
    if value is None:
        return None
    data = _blob(value)
    if len(data) > limit or not _LABEL.fullmatch(data):
        raise _InvalidRecord
    return bytes(data).decode("ascii")


def _step(kind: object, status: object, data: object) -> _Step:
    if not isinstance(kind, int) or not isinstance(status, int):
        raise _InvalidRecord
    fields = dict(_fields(_blob(data), {1, 4, 8, 32}))
    tool = None
    if kind == _GENERIC_TOOL and 4 in fields:
        tool = _label(dict(_fields(_blob(fields[4]), {2})).get(2), 512)
    try:
        return _Step(
            kind,
            status,
            _time(fields.get(1)),
            _time(fields.get(32)),
            _time(fields.get(8)),
            tool,
        )
    except OverflowError:
        raise _InvalidRecord from None


def _indices(value: _PbValue) -> Iterator[int]:
    if isinstance(value, int):
        yield value
    else:
        pos = 0
        while pos < len(value):
            index, pos = _varint(value, pos)
            yield index


def _model_call(data: object, steps: dict[int, _Step]) -> _Call | None:
    chat = None
    planner_index = None
    injected = False
    # CortexStepGeneratorMetadata carries a single ChatModelMetadata and links
    # all generated steps, including the planner response and its tool steps.
    for number, value in _fields(_blob(data), {1, 2, 7}):
        if number == 1:
            chat = _blob(value)
        elif number == 2:
            for index in _indices(value):
                step = steps.get(index)
                if step and step.kind == _PLANNER_RESPONSE:
                    if planner_index is not None and planner_index != index:
                        raise _InvalidRecord
                    planner_index = index
        else:
            _blob(value)
            injected = True
    if chat is None:
        if injected:
            return None
        raise _InvalidRecord
    if injected or planner_index is None:
        raise _InvalidRecord
    fields = dict(_fields(chat, {4, 19, 22}))
    model = _label(fields.get(22, fields.get(19)), 255) or "unknown"
    usage = _usage(_blob(fields[4])) if 4 in fields else empty_tokens()
    return _Call(planner_index, model, usage)


def _usage(data: memoryview) -> dict[str, int]:
    fields = dict(_fields(data, {2, 3, 4, 5, 9}))
    uncached, output, writes, reads, reasoning = (
        _number(fields, n) for n in (2, 3, 4, 5, 9)
    )
    # Antigravity stores the three input categories separately. Its output field
    # includes reasoning, as confirmed against response_output_tokens.
    if reasoning > output or uncached + writes + reads + output > MAX_BIGINT:
        raise _InvalidRecord
    return tokens(
        uncached=uncached,
        cached=reads,
        cache_write=writes,
        visible=output - reasoning,
        reasoning=reasoning,
    )


def _normalize(
    snapshot: Snapshot,
    machine: str,
    external_id: str,
    steps: dict[int, _Step],
    calls: dict[int, _Call],
) -> None:
    conversation_id = f"antigravity:{external_id}"
    turn: dict[str, Any] | None = None
    last_step: _Step | None = None
    turns_by_planner: dict[int, dict[str, Any] | None] = {}
    timestamps: list[datetime] = []
    for idx, step in sorted(steps.items()):
        timestamps.extend(
            time for time in (step.created, step.started, step.completed) if time
        )
        if step.kind == _USER_INPUT:
            _finish(turn, last_step)
            turn = new_turn(conversation_id, str(idx), step.created)
            snapshot.turns.append(turn)
            last_step = None
        elif step.kind in (_PLANNER_RESPONSE, _GENERIC_TOOL):
            last_step = step
        if step.kind == _PLANNER_RESPONSE:
            turns_by_planner[idx] = turn
        if step.tool is not None:
            if turn is not None:
                turn["tool_calls"] += 1
            _append_tool(
                snapshot, conversation_id, idx, step, turn["id"] if turn else None
            )

    _finish(turn, last_step)

    totals = empty_tokens()
    models: set[str] = set()
    matched_planners: set[int] = set()
    for idx, call in sorted(calls.items()):
        if call.planner_index in matched_planners:
            snapshot.malformed_records += 1
            continue
        matched_planners.add(call.planner_index)
        add_tokens(totals, call.usage)
        models.add(call.model)
        planner = steps[call.planner_index]
        turn = turns_by_planner[call.planner_index]
        if turn is not None:
            turn["model_calls"] += 1
            add_tokens(turn, call.usage)
        snapshot.model_calls.append(
            {
                "id": f"{conversation_id}:model:{idx}",
                "conversation_id": conversation_id,
                "turn_id": turn["id"] if turn else None,
                "sequence": idx,
                "timestamp": iso(planner.started or planner.created),
                "model": call.model,
                **call.usage,
            }
        )

    start, end = min(timestamps, default=None), max(timestamps, default=None)
    snapshot.conversations.append(
        {
            "id": conversation_id,
            "provider": "antigravity",
            "external_id": external_id,
            "source_machine": machine,
            "project": "outside-project",
            "project_source": "none",
            "started_at": iso(start),
            "ended_at": iso(end),
            "duration_seconds": (end - start).total_seconds()
            if start and end
            else None,
            "source": "local-sqlite",
            "models": sorted(models)[:MAX_MODELS_PER_CONVERSATION],
            "iterations": len(snapshot.turns),
            "model_calls": len(snapshot.model_calls),
            "tool_calls": len(snapshot.tool_calls),
            "compactions": 0,
            "event_count": len(steps) + len(snapshot.model_calls),
            "content_hash": digest_records((steps, snapshot.model_calls)),
            **totals,
        }
    )


def _finish(turn: dict[str, Any] | None, step: _Step | None) -> None:
    if (
        turn is not None
        and step is not None
        and step.kind == _PLANNER_RESPONSE
        and step.status == _DONE
    ):
        finish_turn(turn, step.completed)


def _append_tool(
    snapshot: Snapshot, conversation_id: str, idx: int, step: _Step, turn_id: str | None
) -> None:
    outcomes: dict[int, ToolOutcome] = {_DONE: "completed", _ERROR: "failed"}
    outcome = outcomes.get(step.status, "unknown")
    snapshot.tool_calls.append(
        {
            "id": f"{conversation_id}:tool:{idx}",
            "conversation_id": conversation_id,
            "turn_id": turn_id,
            "sequence": idx,
            "timestamp": iso(step.started or step.created),
            "tool_name": step.tool,
            "outer_tool_name": step.tool,
            "outcome": outcome,
            "outcome_source": "sqlite-step-status",
        }
    )
