"""Usage insight indicators computed from SQL aggregates (G1L-908).

``compute_insights`` in ``insights_report`` derives the indicators from a complete
dashboard dataset and stays the reference that the analytics package is
cross-checked against. This module returns the same values without materializing
that dataset, so ``report insights`` covers long histories in bounded memory:

- one small index of the selected conversations (identifier, provider, project,
  external key, and bounds), charged to the dashboard's 128 MiB index budget;
- per-table ``GROUP BY`` aggregates keyed by conversation and, where an indicator
  needs it, by model, UTC day, or status, so their size follows conversations and
  active days rather than records;
- one window-function query for repeated tool runs, which returns a single row.

The dashboard's "all" range selection is translated into SQL predicates. Stored
timestamps are canonical, fixed-width UTC strings (migration 0003 and snapshot
validation), so comparing them in binary order equals comparing their instants;
the millisecond bounds of the dashboard become string bounds below. Token sums are
split in two 32-bit halves so that no database integer can overflow. Replicated
model calls are excluded by ``report_statement`` exactly like everywhere else.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, case, func, literal_column, or_, select, true
from sqlalchemy.engine import Connection
from sqlalchemy.sql import ColumnElement, Subquery

from cli_consumption.adapters.registry import ADAPTER_SPECS
from cli_consumption.dashboard import (
    INSIGHT_MEASURED_SEMANTICS,
    _IndexBudget,
    _insight_signals,
    _round_timestamp,
)
from cli_consumption.insights_report import (
    _SIGNAL_KEYS,
    FREQUENT_COMPACTIONS,
    LOW_CACHE_MIN_INPUT_TOKENS,
    LOW_CACHE_RATE,
    TREND_WEEKS,
    _cache_rows_from_groups,
    _code_units,
    _epoch_ms,
    _share,
)
from cli_consumption.reporting import (
    ExportWindow,
    ReportFilters,
    _binary_order,
    report_statement,
)
from cli_consumption.storage import Conversation
from cli_consumption.timestamps import canonical_timestamp
from cli_consumption.usage_report import UNTIMED_SEMANTICS

_DAY_MS = 86_400_000
_HALF = 4_294_967_296
_MAX_BIGINT = 9_223_372_036_854_775_807
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# Share-safe datasets round epochs through ``datetime``; values outside its range
# become null there, so they are null here too.
_MIN_DAY_EPOCH_MS = (datetime(1, 1, 1, tzinfo=UTC) - _EPOCH) // timedelta(
    milliseconds=1
)
_MAX_DAY_EPOCH_MS = (datetime(9999, 12, 31, tzinfo=UTC) - _EPOCH) // timedelta(
    milliseconds=1
) + (_DAY_MS - 1)
_YIELD = 1_000


@dataclass(frozen=True, slots=True)
class _Conversation:
    provider: str
    project: str
    semantics: str
    in_range: bool


@dataclass(frozen=True, slots=True)
class _Range:
    """The dashboard's "all" range in epoch milliseconds (see ``_all_range``)."""

    start: int | None
    end: int | None
    all_history: bool
    share_safe: bool


def sql_insights(
    connection: Connection,
    *,
    window: ExportWindow,
    filters: ReportFilters,
    share_safe: bool,
    models: dict[str, str],
    projects: dict[str, str],
) -> dict[str, Any]:
    """Return ``compute_insights`` of the dashboard dataset, computed in SQL.

    ``models`` and ``projects`` are the share-safe aliases of the same selection
    (empty outside share-safe mode). Labels without an alias become
    ``model-unmapped`` / ``project-unmapped`` exactly like the dashboard.
    """
    token_semantics: dict[str, str] = {
        spec.name: spec.token_semantics for spec in ADAPTER_SPECS
    }
    untimed_providers = sorted(
        name for name, kind in token_semantics.items() if kind in UNTIMED_SEMANTICS
    )

    def selected(table_name: str, *, deduplicate: bool = True) -> Subquery:
        return (
            report_statement(
                connection,
                table_name,
                window,
                filters=filters,
                deduplicate=deduplicate,
            )
            .order_by(None)
            .subquery(f"insight_{table_name}")
        )

    conversations_sql = selected("conversations", deduplicate=False)
    turns_sql = selected("turns", deduplicate=False)
    calls_sql = selected("model_calls")
    tools_sql = selected("tool_calls")
    work_sql = selected("work_items")
    samples_sql = selected("context_samples")
    compactions_sql = selected("compaction_events")
    subagents_sql = selected("subagents", deduplicate=False)
    runs_sql = selected("ingestion_runs")

    def binary(column: Any) -> Any:
        return _binary_order(connection, column)

    # The "all" range ends on the UTC day of the latest dated record.
    latest_text: list[str] = []
    for table, columns in (
        (conversations_sql, ("started_at", "ended_at")),
        (turns_sql, ("started_at", "ended_at")),
        (calls_sql, ("timestamp",)),
        (tools_sql, ("timestamp",)),
        (samples_sql, ("timestamp",)),
        (compactions_sql, ("timestamp",)),
        (runs_sql, ("ingested_at",)),
    ):
        for column in columns:
            value = connection.execute(
                select(func.max(binary(table.c[column])))
            ).scalar()
            if value is not None:
                latest_text.append(str(value))
    latest_epochs: list[int] = []
    for table, column in (
        (work_sql, "started_at_ms"),
        (subagents_sql, "created_at_ms"),
    ):
        values = table.c[column]
        statement = select(func.max(values))
        if share_safe:
            statement = statement.where(_day_epoch_valid(values))
        value = connection.execute(statement).scalar()
        if value is not None:
            latest_epochs.append(int(value))
    bounds = _range(window, share_safe, latest_text, latest_epochs)
    lower, upper = _text_bounds(bounds)

    def in_range(column: Any) -> ColumnElement[bool]:
        """``in_range`` of the dashboard selection for a stored timestamp."""
        if bounds.end is None:
            return true()
        conditions = []
        if lower is not None:
            conditions.append(binary(column) >= lower)
        if upper is not None:
            conditions.append(binary(column) < upper)
        inside = and_(true(), *conditions)
        if bounds.start is None:
            return or_(column.is_(None), inside)
        return and_(column.is_not(None), inside)

    def in_epoch_range(column: Any) -> ColumnElement[bool]:
        """``in_epoch_range`` for a stored epoch in milliseconds."""
        valid = column.is_not(None)
        if share_safe:
            valid = and_(valid, _day_epoch_valid(column))
        conditions = []
        if bounds.start is not None:
            conditions.append(column >= bounds.start)
        if bounds.end is not None:
            limit = (
                bounds.end // _DAY_MS * _DAY_MS + _DAY_MS - 1
                if share_safe
                else bounds.end
            )
            if limit < _MAX_BIGINT:
                conditions.append(column <= limit)
        inside = and_(true(), *conditions)
        if bounds.start is None:
            return or_(~valid, inside)
        return and_(valid, inside)

    # Selected conversations, in the dashboard's key order.
    budget = _IndexBudget()
    conversations: dict[str, _Conversation] = {}
    external_keys: dict[tuple[str, str, str], str] = {}
    for row in _stream(
        connection,
        select(
            conversations_sql.c.id,
            conversations_sql.c.provider,
            conversations_sql.c.project,
            conversations_sql.c.source_machine,
            conversations_sql.c.external_id,
            conversations_sql.c.started_at,
            conversations_sql.c.ended_at,
        ).order_by(conversations_sql.c.id),
    ):
        identifier = str(row.id)
        external = (str(row.provider), str(row.source_machine), str(row.external_id))
        budget.charge_conversation(identifier, external)
        project = str(row.project)
        conversations[identifier] = _Conversation(
            provider=str(row.provider),
            project=(
                projects.get(project, "project-unmapped") if share_safe else project
            ),
            semantics=token_semantics.get(str(row.provider), "unavailable"),
            in_range=_conversation_in_range(
                bounds, row.started_at, row.ended_at, share_safe
            ),
        )
        external_keys[external] = identifier

    providers = {conversation.provider for conversation in conversations.values()}
    stored = _insight_signals(
        connection, providers, token_semantics, share_safe=share_safe
    )
    signals = {name: set(stored.get(key, ())) for name, key in _SIGNAL_KEYS.items()}

    def provider(key: str) -> str:
        conversation = conversations.get(key)
        return "unknown" if conversation is None else conversation.provider

    def measured(key: str) -> bool:
        conversation = conversations.get(key)
        return (
            conversation is not None
            and conversation.semantics in INSIGHT_MEASURED_SEMANTICS
        )

    # Model calls: (conversation, model) -> calls, input, cache reads, total.
    call_turns = turns_sql.alias("insight_call_turns")
    owner = Conversation.__table__.alias("insight_call_owner")
    untimed = owner.c.provider.in_(untimed_providers)
    call_filter: ColumnElement[bool] = true()
    if not bounds.all_history:
        call_filter = or_(
            untimed,
            and_(
                calls_sql.c.timestamp.is_not(None),
                in_range(calls_sql.c.timestamp),
                or_(
                    calls_sql.c.turn_id.is_(None),
                    call_turns.c.id.is_(None),
                    in_range(call_turns.c.started_at),
                ),
            ),
        )
    call_groups: dict[tuple[str, str], list[int]] = {}
    for row in _stream(
        connection,
        select(
            calls_sql.c.conversation_id,
            calls_sql.c.model,
            func.count().label("calls"),
            *_split_sums(
                calls_sql, "input_tokens", "cached_input_tokens", "total_tokens"
            ),
        )
        .select_from(
            calls_sql.join(owner, owner.c.id == calls_sql.c.conversation_id).outerjoin(
                call_turns, call_turns.c.id == calls_sql.c.turn_id
            )
        )
        .where(call_filter)
        .group_by(calls_sql.c.conversation_id, calls_sql.c.model),
    ):
        key = str(row.conversation_id)
        conversation = conversations.get(key)
        if conversation is None:
            continue
        if (
            not bounds.all_history
            and conversation.semantics in UNTIMED_SEMANTICS
            and not conversation.in_range
        ):
            continue
        model = str(row.model)
        label = models.get(model, "model-unmapped") if share_safe else model
        call_groups[(key, label)] = [
            int(row.calls),
            _joined(row, "input_tokens"),
            _joined(row, "cached_input_tokens"),
            _joined(row, "total_tokens"),
        ]

    # Turns: (conversation, UTC day, status) -> turns.
    turn_groups: list[tuple[str, str | None, str, int]] = [
        (str(row.conversation_id), row.day, str(row.status), int(row.turns))
        for row in _stream(
            connection,
            select(
                turns_sql.c.conversation_id,
                _utc_day(turns_sql.c.started_at).label("day"),
                turns_sql.c.status,
                func.count().label("turns"),
            )
            .where(in_range(turns_sql.c.started_at))
            .group_by(
                turns_sql.c.conversation_id,
                _utc_day(turns_sql.c.started_at),
                turns_sql.c.status,
            ),
        )
        if str(row.conversation_id) in conversations
    ]
    compaction_groups: list[tuple[str, str | None, int]] = [
        (str(row.conversation_id), row.day, int(row.events))
        for row in _stream(
            connection,
            select(
                compactions_sql.c.conversation_id,
                _utc_day(compactions_sql.c.timestamp).label("day"),
                func.count().label("events"),
            )
            .where(in_range(compactions_sql.c.timestamp))
            .group_by(
                compactions_sql.c.conversation_id,
                _utc_day(compactions_sql.c.timestamp),
            ),
        )
        if str(row.conversation_id) in conversations
    ]
    sample_input = samples_sql.c.input_tokens
    sample_window = samples_sql.c.context_window_tokens
    # HIGH_PRESSURE (4/5) rewritten so that no database integer overflows:
    # 5i >= 4w <=> i >= w or (w - i) <= floor(i / 4), for i, w >= 0.
    high = case(
        (sample_input >= sample_window, 1),
        (sample_window - sample_input <= sample_input // 4, 1),
        else_=0,
    )
    peaks: dict[str, bool] = {
        str(row.conversation_id): bool(row.high)
        for row in _stream(
            connection,
            select(samples_sql.c.conversation_id, func.max(high).label("high"))
            .where(in_range(samples_sql.c.timestamp))
            .group_by(samples_sql.c.conversation_id),
        )
        if str(row.conversation_id) in conversations
    }
    work_groups: list[tuple[str, str, int]] = [
        (str(row.conversation_id), str(row.status), int(row.items))
        for row in _stream(
            connection,
            select(
                work_sql.c.conversation_id,
                work_sql.c.status,
                func.count().label("items"),
            )
            .where(in_epoch_range(work_sql.c.started_at_ms))
            .group_by(work_sql.c.conversation_id, work_sql.c.status),
        )
        if str(row.conversation_id) in conversations
    ]
    tool_conversations = {
        str(row.conversation_id)
        for row in _stream(
            connection,
            select(tools_sql.c.conversation_id)
            .where(in_range(tools_sql.c.timestamp))
            .group_by(tools_sql.c.conversation_id),
        )
    }

    children: set[str] = set()
    for row in _stream(
        connection,
        select(
            subagents_sql.c.provider,
            subagents_sql.c.source_machine,
            subagents_sql.c.child_thread_id,
        ).distinct(),
    ):
        child = external_keys.get(
            (str(row.provider), str(row.source_machine), str(row.child_thread_id))
        )
        if child is not None:
            children.add(child)

    active = (
        {key for key, _day, _status, _count in turn_groups}
        | {key for key, _model in call_groups}
        | tool_conversations
    )
    present = sorted(
        {
            conversation.provider
            for key, conversation in conversations.items()
            if conversation.in_range or key in active
        },
        key=_code_units,
    )

    def coverage(covered: set[str]) -> dict[str, list[str]]:
        return {
            "providers": [value for value in present if value in covered],
            "unavailable_providers": [
                value for value in present if value not in covered
            ],
        }

    # Cache efficiency.
    input_tokens = cache_read = 0
    sessions: dict[str, list[int]] = {}
    by_model: dict[str, list[int]] = {}
    by_project: dict[str, list[int]] = {}
    for (key, model), (_calls, total, cached, _all) in call_groups.items():
        if not measured(key) or provider(key) not in signals["cache"]:
            continue
        input_tokens += total
        cache_read += cached
        for groups, label in (
            (sessions, key),
            (by_model, model or "unknown"),
            (by_project, conversations[key].project or "unknown"),
        ):
            entry = groups.setdefault(label, [0, 0])
            entry[0] += total
            entry[1] += cached
    eligible = [
        entry for entry in sessions.values() if entry[0] >= LOW_CACHE_MIN_INPUT_TOKENS
    ]

    # Compactions and their weekly trend.
    events = 0
    per_session: dict[str, int] = {}
    weeks: dict[str, list[int]] = {}
    for key, day, count in compaction_groups:
        if provider(key) not in signals["compaction"]:
            continue
        events += count
        per_session[key] = per_session.get(key, 0) + count
        week = _week(day)
        if week is not None:
            weeks.setdefault(week, [0, 0])[0] += count
    compaction_turns = 0
    closed = aborted = 0
    for key, day, status, count in turn_groups:
        if provider(key) in signals["compaction"]:
            compaction_turns += count
            week = _week(day)
            if week is not None:
                weeks.setdefault(week, [0, 0])[1] += count
        if provider(key) in signals["aborts"] and status in {"completed", "aborted"}:
            closed += count
            aborted += count if status == "aborted" else 0
    trend = [
        {
            "week": week,
            "events": week_events,
            "turns": week_turns,
            "per_100_turns": 100 * week_events / week_turns if week_turns else None,
        }
        for week, (week_events, week_turns) in sorted(weeks.items())[-TREND_WEEKS:]
    ]

    finished = failed = 0
    for key, status, count in work_groups:
        if provider(key) in signals["work_items"] and status in {
            "completed",
            "failed",
        }:
            finished += count
            failed += count if status == "failed" else 0

    total_tokens = delegated_tokens = 0
    delegated_sessions: set[str] = set()
    for (key, _model), (_calls, _input, _cached, tokens) in call_groups.items():
        if not measured(key) or provider(key) not in signals["delegation"]:
            continue
        total_tokens += tokens
        if key in children:
            delegated_tokens += tokens
            delegated_sessions.add(key)

    high_sessions = sum(peaks.values())
    return {
        "cache": {
            **coverage(signals["cache"]),
            "input_tokens": input_tokens,
            "cache_read_tokens": cache_read,
            "rate": _share(cache_read, input_tokens),
            "by_model": _cache_rows_from_groups(by_model, "Other models"),
            "by_project": _cache_rows_from_groups(by_project, "Other projects"),
            "eligible_sessions": len(eligible),
            "low_cache_sessions": sum(
                Decimal(cached) < LOW_CACHE_RATE * Decimal(total)
                for total, cached in eligible
            ),
        },
        "compaction": {
            **coverage(signals["compaction"]),
            "events": events,
            "turns": compaction_turns,
            "per_100_turns": (
                100 * events / compaction_turns if compaction_turns else None
            ),
            "compacted_sessions": len(per_session),
            "frequent_sessions": sum(
                count >= FREQUENT_COMPACTIONS for count in per_session.values()
            ),
            "trend": trend,
        },
        "pressure": {
            **coverage(signals["pressure"]),
            "sampled_sessions": len(peaks),
            "high_pressure_sessions": high_sessions,
            "share": _share(high_sessions, len(peaks)),
        },
        "aborts": {
            **coverage(signals["aborts"]),
            "closed_turns": closed,
            "aborted_turns": aborted,
            "rate": _share(aborted, closed),
        },
        "work_items": {
            **coverage(signals["work_items"]),
            "finished": finished,
            "failed": failed,
            "rate": _share(failed, finished),
        },
        "tool_repeats": {
            **coverage(signals["tool_runs"]),
            **_tool_repeats(connection, tools_sql, turns_sql, in_range, share_safe),
        },
        "delegation": {
            **coverage(signals["delegation"]),
            "total_tokens": total_tokens,
            "delegated_tokens": delegated_tokens,
            "share": _share(delegated_tokens, total_tokens),
            "delegated_sessions": len(delegated_sessions),
        },
    }


def _tool_repeats(
    connection: Connection,
    tools_sql: Subquery,
    turns_sql: Subquery,
    in_range: Any,
    share_safe: bool,
) -> dict[str, Any]:
    """Count runs of identical consecutive tool names inside each selected turn.

    A run is counted where it reaches its third call: the name equals the two
    previous names of the turn and differs from (or has no) third previous name.
    Calls of a turn are ordered by sequence, then by identifier like the dataset.
    """
    if share_safe:
        return {
            "available": False,
            "tool_turns": None,
            "turns_with_runs": None,
            "runs": None,
            "share": None,
        }
    turn = turns_sql.alias("insight_tool_turns")
    name = tools_sql.c.tool_name

    def previous(offset: int) -> Any:
        return (
            func.lag(name, offset)
            .over(
                partition_by=tools_sql.c.turn_id,
                order_by=(tools_sql.c.sequence, tools_sql.c.id),
            )
            .label(f"previous_{offset}")
        )

    ordered = (
        select(
            tools_sql.c.turn_id,
            name.label("name"),
            previous(1),
            previous(2),
            previous(3),
        )
        .select_from(tools_sql.join(turn, turn.c.id == tools_sql.c.turn_id))
        .where(in_range(tools_sql.c.timestamp))
        .subquery("insight_tool_sequence")
    )
    starts = case(
        (
            and_(
                ordered.c.previous_1 == ordered.c.name,
                ordered.c.previous_2 == ordered.c.name,
                or_(
                    ordered.c.previous_3.is_(None),
                    ordered.c.previous_3 != ordered.c.name,
                ),
            ),
            1,
        ),
        else_=0,
    )
    per_turn = (
        select(func.sum(starts).label("runs"))
        .group_by(ordered.c.turn_id)
        .subquery("insight_tool_runs")
    )
    row = connection.execute(
        select(
            func.count().label("turns"),
            func.coalesce(func.sum(case((per_turn.c.runs > 0, 1), else_=0)), 0).label(
                "turns_with_runs"
            ),
            func.coalesce(func.sum(per_turn.c.runs), 0).label("runs"),
        )
    ).one()
    tool_turns = int(row.turns)
    turns_with_runs = int(row.turns_with_runs)
    return {
        "available": True,
        "tool_turns": tool_turns,
        "turns_with_runs": turns_with_runs,
        "runs": int(row.runs),
        "share": _share(turns_with_runs, tool_turns),
    }


def _range(
    window: ExportWindow,
    share_safe: bool,
    latest_text: list[str],
    latest_epochs: list[int],
) -> _Range:
    """Mirror ``_all_range`` from the latest stored instants of the selection."""
    dates: list[int] = [
        epoch for epoch in map(_epoch_ms, latest_text) if epoch is not None
    ]
    dates.extend(latest_epochs)
    metadata = (
        window.metadata(day_precision=share_safe)
        if window.bounded
        else {"since": None, "until": None}
    )
    export_start = _epoch_ms(metadata["since"])
    exclusive_end = _epoch_ms(metadata["until"])
    export_end = None if exclusive_end is None else exclusive_end - 1
    if dates:
        latest = max(dates)
    elif export_end is not None:
        latest = export_end
    elif export_start is not None:
        latest = export_start
    else:
        return _Range(None, None, True, share_safe)
    maximum = latest // _DAY_MS * _DAY_MS + _DAY_MS - 1
    if export_end is not None and export_end < maximum:
        maximum = export_end
    if export_start is not None and maximum < export_start:
        maximum = export_start
    return _Range(
        export_start,
        maximum,
        export_start is None and export_end is None,
        share_safe,
    )


def _text_bounds(bounds: _Range) -> tuple[str | None, str | None]:
    """Return inclusive lower and exclusive upper timestamp strings.

    A dataset timestamp's epoch is its instant floored to the millisecond (rounded
    to its UTC day in share-safe output), so ``start <= epoch`` holds exactly when
    the stored string is at least ``start`` and ``epoch <= end`` exactly when it
    is below the next millisecond (next UTC day). ``None`` means unbounded: the
    start always comes from a valid instant, and an end past year 9999 (from a
    stored epoch) bounds no stored timestamp.
    """
    lower = None if bounds.start is None else _millisecond_text(bounds.start)
    if bounds.end is None:
        return lower, None
    limit = (
        bounds.end // _DAY_MS * _DAY_MS + _DAY_MS
        if bounds.share_safe
        else bounds.end + 1
    )
    return lower, _millisecond_text(limit)


def _millisecond_text(value: int) -> str | None:
    try:
        return canonical_timestamp(_EPOCH + timedelta(milliseconds=value))
    except (OverflowError, ValueError):
        return None


def _day_epoch_valid(column: Any) -> ColumnElement[bool]:
    return and_(column >= _MIN_DAY_EPOCH_MS, column <= _MAX_DAY_EPOCH_MS)


def _conversation_in_range(
    bounds: _Range, started: Any, ended: Any, share_safe: bool
) -> bool:
    if bounds.end is None:
        return True
    if share_safe:
        started, ended = _round_timestamp(started), _round_timestamp(ended)
    first = _epoch_ms(started)
    last = _epoch_ms(ended)
    if first is None and last is None:
        return False
    return (bounds.start is None or last is None or last >= bounds.start) and (
        first is None or first <= bounds.end
    )


def _week(day: Any) -> str | None:
    """Return the Monday of a stored UTC day's ISO week, or None when undated."""
    if not isinstance(day, str):
        return None
    try:
        value = date.fromisoformat(day)
    except ValueError:
        return None
    return (value - timedelta(days=value.weekday())).isoformat()


def _utc_day(column: Any) -> Any:
    """The UTC date of a canonical timestamp, rendered identically on every use."""
    return func.substr(column, literal_column("1"), literal_column("10"))


def _split_sums(table: Subquery, *columns: str) -> list[Any]:
    """Sum non-negative BIGINT columns as high and low 32-bit halves."""
    sums = []
    for column in columns:
        value = table.c[column]
        sums.append(func.sum(value // _HALF).label(f"{column}_high"))
        sums.append(func.sum(value % _HALF).label(f"{column}_low"))
    return sums


def _joined(row: Any, column: str) -> int:
    high = getattr(row, f"{column}_high")
    low = getattr(row, f"{column}_low")
    return int(high or 0) * _HALF + int(low or 0)


def _stream(connection: Connection, statement: Any) -> Iterator[Any]:
    result = connection.execution_options(
        stream_results=True, yield_per=_YIELD
    ).execute(statement)
    yield from result.yield_per(_YIELD)
