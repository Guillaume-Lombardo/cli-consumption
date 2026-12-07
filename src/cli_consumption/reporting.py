from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from sqlite3 import Connection as SQLiteConnection
from time import monotonic
from typing import Any
from typing import cast as type_cast

from sqlalchemy import (
    BigInteger,
    Integer,
    LargeBinary,
    Text,
    and_,
    case,
    cast,
    exists,
    func,
    literal,
    or_,
    select,
    union_all,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.sql import Select, Subquery

from cli_consumption.models import MAX_BIGINT
from cli_consumption.replica_order import REPLICA_TIE_BREAKERS
from cli_consumption.storage import (
    TABLES,
    Conversation,
    ModelCall,
    RateLimitSample,
    Subagent,
    TurnSetting,
)
from cli_consumption.timestamps import canonical_timestamp

DATE_VALUE = re.compile(r"\d{4}-\d{2}-\d{2}")
CONVERSATION_CHILDREN = frozenset(
    {
        "turns",
        "model_calls",
        "tool_calls",
        "work_items",
        "context_samples",
        "turn_settings",
        "compaction_events",
        "rate_limit_samples",
    }
)
REPORT_TABLES = (
    "conversations",
    "turns",
    "model_calls",
    "tool_calls",
    "work_items",
    "context_samples",
    "turn_settings",
    "compaction_events",
    "subagents",
    "ingestion_runs",
)
# Stored columns that no reporting, dashboard, or CSV contract publishes yet. Only
# snapshot extraction, which transfers stored rows between databases, selects them.
UNREPORTED_COLUMNS: dict[str, frozenset[str]] = {
    "conversations": frozenset({"normalization_version"}),
    "model_calls": frozenset({"cache_write_1h_input_tokens", "dedup_key"}),
    "tool_calls": frozenset({"outcome", "outcome_source"}),
}
# Additive token counters stored on conversations, turns, and model calls.
COUNTER_TOKEN_COLUMNS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "uncached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "visible_output_tokens",
    "unattributed_tokens",
    "total_tokens",
)


def reported_columns(table_name: str) -> list[str]:
    """Return the stored column names a reporting surface may expose, in order."""
    model = TABLES.get(table_name)
    if model is None:
        raise ValueError(f"Unknown table: {table_name}")
    hidden = UNREPORTED_COLUMNS.get(table_name, frozenset())
    return [
        column.name for column in model.__table__.columns if column.name not in hidden
    ]


@contextmanager
def report_snapshot(
    engine: Engine,
    *,
    timeout_seconds: float | None = None,
) -> Iterator[Connection]:
    with engine.connect() as original_connection:
        connection = original_connection
        if connection.dialect.name == "postgresql":
            connection = connection.execution_options(isolation_level="REPEATABLE READ")
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN DEFERRED")
            driver_connection = connection.connection.driver_connection
            set_progress_handler = getattr(
                driver_connection,
                "set_progress_handler",
                None,
            )
            if timeout_seconds is not None and set_progress_handler is not None:
                deadline = monotonic() + timeout_seconds
                set_progress_handler(
                    lambda: int(monotonic() >= deadline),
                    10_000,
                )
            try:
                yield connection
            finally:
                if timeout_seconds is not None and set_progress_handler is not None:
                    set_progress_handler(None, 0)
                connection.rollback()
            return
        with connection.begin():
            if timeout_seconds is not None and connection.dialect.name == "postgresql":
                connection.exec_driver_sql(
                    "SET LOCAL statement_timeout = "
                    f"{max(1, int(timeout_seconds * 1_000))}"
                )
            yield connection


@dataclass(frozen=True, slots=True)
class ExportWindow:
    since: datetime | None = None
    until: datetime | None = None

    def __post_init__(self) -> None:
        for value in (self.since, self.until):
            if value is not None and (
                value.tzinfo is None or value.utcoffset() is None
            ):
                raise ValueError("export bounds must include a timezone")
        if (
            self.since is not None
            and self.until is not None
            and self.since >= self.until
        ):
            raise ValueError("export start must be earlier than export end")

    @property
    def bounded(self) -> bool:
        return self.since is not None or self.until is not None

    def metadata(self, *, day_precision: bool = False) -> dict[str, str | None]:
        since, until = self.since, self.until
        if day_precision:
            since = _day_floor(since)
            until = _day_ceiling(until)
        return {
            "since": _utc_iso(since),
            "until": _utc_iso(until),
        }


@dataclass(frozen=True, slots=True)
class ReportEstimate:
    records: int
    scalar_bytes: int


@dataclass(frozen=True, slots=True)
class ReportFilters:
    providers: tuple[str, ...] = ()
    machines: tuple[str, ...] = ()
    projects: tuple[str, ...] = ()
    models: tuple[str, ...] = ()


def parse_export_window(
    since: str | None = None, until: str | None = None
) -> ExportWindow:
    return ExportWindow(
        since=_parse_bound(since, end=False),
        until=_parse_bound(until, end=True),
    )


def iter_report_rows(
    connection: Connection,
    table_name: str,
    window: ExportWindow | None = None,
    *,
    batch_size: int = 1_000,
    filters: ReportFilters | None = None,
    include_unreported: bool = False,
    deduplicate: bool = True,
) -> Iterator[dict[str, Any]]:
    statement = report_statement(
        connection,
        table_name,
        window,
        filters=filters,
        include_unreported=include_unreported,
        deduplicate=deduplicate,
    )
    result = connection.execution_options(
        stream_results=True, yield_per=batch_size
    ).execute(statement)
    for row in result.mappings().yield_per(batch_size):
        yield dict(row)


def estimate_report(
    connection: Connection,
    window: ExportWindow | None = None,
    *,
    filters: ReportFilters | None = None,
) -> ReportEstimate:
    """Estimate a complete report selection without materializing its rows."""
    result = connection.execute(
        report_estimate_statement(connection, window, filters=filters)
    )
    records = 0
    scalar_bytes = 0
    for row in result.mappings():
        records += int(row["records"])
        scalar_bytes += int(row["scalar_bytes"])
    return ReportEstimate(records=records, scalar_bytes=scalar_bytes)


def report_estimate_statement(
    connection: Connection,
    window: ExportWindow | None = None,
    *,
    table_names: tuple[str, ...] = REPORT_TABLES,
    filters: ReportFilters | None = None,
    include_unreported: bool = False,
    deduplicate: bool = True,
) -> Any:
    """Build one statement so all table estimates share one database snapshot."""
    active_window = window or ExportWindow()
    estimates = []
    for table_name in table_names:
        selected = report_statement(
            connection,
            table_name,
            active_window,
            filters=filters,
            include_unreported=include_unreported,
            deduplicate=deduplicate,
        ).order_by(None)
        rows = selected.subquery(f"selected_{table_name}")
        byte_lengths = [_byte_length(column, connection) for column in rows.c]
        row_bytes = sum(byte_lengths[1:], byte_lengths[0])
        estimates.append(
            select(
                literal(table_name).label("table_name"),
                func.count().label("records"),
                func.coalesce(func.sum(row_bytes), 0).label("scalar_bytes"),
            ).select_from(rows)
        )
    return union_all(*estimates)


def _byte_length(column: Any, connection: Connection) -> Any:
    if connection.dialect.name == "sqlite":
        return func.coalesce(func.length(cast(column, LargeBinary)), 0)
    if connection.dialect.name == "postgresql":
        return func.coalesce(func.octet_length(cast(column, Text)), 0)
    return func.coalesce(func.length(cast(column, Text)), 0)


def report_statement(
    connection: Connection,
    table_name: str,
    window: ExportWindow | None = None,
    *,
    filters: ReportFilters | None = None,
    include_unreported: bool = False,
    deduplicate: bool = True,
) -> Select[Any]:
    """Select one table's reported rows for a window and filters.

    With ``deduplicate`` (the default for every reporting surface), replicated
    model calls are excluded and the call and token counters of their
    conversations, turns, and subagent relationships exclude them too (ADR 0010).
    Snapshot extraction disables it to transfer stored rows unchanged.
    """
    model = (
        RateLimitSample
        if include_unreported and table_name == "rate_limit_samples"
        else TABLES.get(table_name)
    )
    if model is None:
        raise ValueError(f"Unknown table: {table_name}")
    table = model.__table__
    active_filters = filters or ReportFilters()
    selected = _selected_conversations(
        connection,
        window or ExportWindow(),
        active_filters,
    )
    names = (
        [column.name for column in table.columns]
        if include_unreported
        else reported_columns(table_name)
    )
    statement = (
        _deduplicated_statement(connection, table_name, names)
        if deduplicate and table_name in TABLES
        else select(*(table.c[name] for name in names))
    )
    active_window = window or ExportWindow()
    selection_is_filtered = active_window.bounded or active_filters != ReportFilters()
    if selection_is_filtered:
        if table_name == "conversations":
            statement = statement.where(table.c.id.in_(selected))
        elif table_name in CONVERSATION_CHILDREN:
            statement = statement.where(table.c.conversation_id.in_(selected))
        elif table_name == "subagents":
            statement = statement.where(_subagent_belongs_to_selection(table, selected))
        elif table_name == "ingestion_runs" and active_window.bounded:
            statement = statement.where(
                _timestamp_conditions(table.c.ingested_at, active_window)
            )
    if table_name == "ingestion_runs" and active_filters.providers:
        statement = statement.where(table.c.provider.in_(active_filters.providers))
    return statement.order_by(*table.primary_key)


def replicated_calls(
    connection: Connection, name: str = "replicated_calls"
) -> Subquery:
    """Select model calls that copy an earlier call with the same ``dedup_key``.

    The owner of a key is its earliest call by timestamp, then stable conversation
    ID, then call sequence, then call ID; untimed calls sort last. Ownership spans
    every stored call, independent of any report filter, so a copy is never counted
    even when its owner falls outside the selection. Calls with a null key are
    never replicas.

    ``inherited`` marks the earliest copy of a key within a conversation that does
    not own the key: the usage that conversation received from another one.
    """
    call = ModelCall.__table__
    shared = (
        select(call.c.dedup_key)
        .where(call.c.dedup_key.is_not(None))
        .group_by(call.c.dedup_key)
        .having(func.count() > 1)
    )
    owner_order = (
        case((call.c.timestamp.is_(None), 1), else_=0),
        _binary_order(connection, call.c.timestamp),
        *(
            call.c[column]
            if column == "sequence"
            else _binary_order(connection, call.c[column])
            for column in REPLICA_TIE_BREAKERS
        ),
    )
    ranked = (
        select(
            call.c.id,
            call.c.conversation_id,
            call.c.turn_id,
            *(call.c[column] for column in COUNTER_TOKEN_COLUMNS),
            func.row_number()
            .over(partition_by=call.c.dedup_key, order_by=owner_order)
            .label("copy_rank"),
            func.first_value(call.c.conversation_id)
            .over(partition_by=call.c.dedup_key, order_by=owner_order)
            .label("owner_conversation_id"),
            func.row_number()
            .over(
                partition_by=(call.c.dedup_key, call.c.conversation_id),
                order_by=owner_order,
            )
            .label("conversation_copy_rank"),
        )
        .where(call.c.dedup_key.in_(shared))
        .subquery(f"{name}_ranked")
    )
    return (
        select(
            ranked.c.id,
            ranked.c.conversation_id,
            ranked.c.turn_id,
            *(ranked.c[column] for column in COUNTER_TOKEN_COLUMNS),
            and_(
                ranked.c.owner_conversation_id != ranked.c.conversation_id,
                ranked.c.conversation_copy_rank == 1,
            ).label("inherited"),
        )
        .where(ranked.c.copy_rank > 1)
        .subquery(name)
    )


def _binary_order(connection: Connection, column: Any) -> Any:
    """Order text by code point on both dialects, independent of locale."""
    if connection.dialect.name == "postgresql":
        return column.collate("C")
    return column


def _deduplicated_statement(
    connection: Connection, table_name: str, names: list[str]
) -> Select[Any]:
    table = TABLES[table_name].__table__
    if table_name == "model_calls":
        replicas = replicated_calls(connection)
        return select(*(table.c[name] for name in names)).where(
            table.c.id.not_in(select(replicas.c.id))
        )
    if table_name in {"conversations", "turns"}:
        owner = "conversation_id" if table_name == "conversations" else "turn_id"
        replicas = replicated_calls(connection)
        removed = (
            select(
                replicas.c[owner].label("owner_id"),
                func.count().label("model_calls"),
                *(
                    _replica_token_sum(connection, replicas.c[column]).label(column)
                    for column in COUNTER_TOKEN_COLUMNS
                ),
            )
            .where(replicas.c[owner].is_not(None))
            .group_by(replicas.c[owner])
            .subquery(f"replicated_{table_name}")
        )
        columns = []
        for name in names:
            if name == "model_calls" or name in COUNTER_TOKEN_COLUMNS:
                kind = Integer if name == "model_calls" else BigInteger
                columns.append(
                    _subtract(table.c[name], removed.c[name], kind).label(name)
                )
            else:
                columns.append(table.c[name])
        return select(*columns).select_from(
            table.outerjoin(removed, removed.c.owner_id == table.c.id)
        )
    if table_name == "subagents" and "tokens_used" in names:
        replicas = replicated_calls(connection, "replicated_child_calls")
        child = Conversation.__table__.alias("replicated_child")
        subagent = Subagent.__table__
        removed_tokens = (
            select(_replica_token_sum(connection, replicas.c.total_tokens))
            .select_from(replicas.join(child, child.c.id == replicas.c.conversation_id))
            .where(
                child.c.provider == subagent.c.provider,
                child.c.external_id == subagent.c.child_thread_id,
                # A thread counter holds each response the child inherited from
                # another conversation once, and never a re-emission of a call.
                replicas.c.inherited,
            )
            .scalar_subquery()
        )
        return select(
            *(
                _subtract(table.c[name], removed_tokens, BigInteger).label(name)
                if name == "tokens_used"
                else table.c[name]
                for name in names
            )
        )
    return select(*(table.c[name] for name in names))


class _SQLiteReplicaTokenSum:
    """Sum exact integers and cap the result at the largest stored counter."""

    def __init__(self) -> None:
        self.total = 0

    def step(self, value: int) -> None:
        self.total += value

    def finalize(self) -> int:
        return min(self.total, MAX_BIGINT)


def _replica_token_sum(connection: Connection, column: Any) -> Any:
    if connection.dialect.name != "sqlite":
        return func.sum(column)
    if not connection.info.get("replica_token_sum_registered"):
        sqlite = type_cast(SQLiteConnection, connection.connection.driver_connection)
        sqlite.create_aggregate(
            "cli_consumption_replica_token_sum", 1, _SQLiteReplicaTokenSum
        )
        connection.info["replica_token_sum_registered"] = True
    return func.cli_consumption_replica_token_sum(column, type_=BigInteger())


def _subtract(stored: Any, removed: Any, kind: type[Integer]) -> Any:
    """Remove replicated counters from a stored counter, never below zero."""
    # PostgreSQL SUM(BIGINT) returns NUMERIC. Compare before narrowing so a
    # removal larger than the stored counter still produces zero.
    amount = func.coalesce(removed, 0)
    return case(
        (stored.is_(None), None),
        (stored > amount, cast(stored - amount, kind)),
        else_=cast(0, kind),
    )


def _selected_conversations(
    connection: Connection,
    window: ExportWindow,
    filters: ReportFilters,
) -> Select[Any]:
    table = Conversation.__table__
    statement = select(table.c.id)
    conditions = []
    if window.bounded:
        started = table.c.started_at
        ended = table.c.ended_at
        conditions.append(or_(started.is_not(None), ended.is_not(None)))
        if window.since is not None:
            bound = canonical_timestamp(window.since)
            conditions.append(
                or_(ended >= bound, and_(ended.is_(None), started >= bound))
            )
        if window.until is not None:
            bound = canonical_timestamp(window.until)
            conditions.append(
                or_(started < bound, and_(started.is_(None), ended < bound))
            )
    if filters.providers:
        conditions.append(table.c.provider.in_(filters.providers))
    if filters.machines:
        conditions.append(table.c.source_machine.in_(filters.machines))
    if filters.projects:
        conditions.append(table.c.project.in_(filters.projects))
    if filters.models:
        model_call = ModelCall.__table__
        turn_setting = TurnSetting.__table__
        model_summary = _conversation_model_membership(
            connection,
            table.c.models_json,
            filters.models,
        )
        conditions.append(
            or_(
                model_summary,
                exists(
                    select(1).where(
                        model_call.c.conversation_id == table.c.id,
                        model_call.c.model.in_(filters.models),
                    )
                ),
                exists(
                    select(1).where(
                        turn_setting.c.conversation_id == table.c.id,
                        turn_setting.c.model.in_(filters.models),
                    )
                ),
            )
        )
    return statement.where(and_(*conditions)) if conditions else statement


def _conversation_model_membership(
    connection: Connection,
    models_json: Any,
    models: tuple[str, ...],
) -> Any:
    if connection.dialect.name == "postgresql":
        values = func.jsonb_array_elements_text(cast(models_json, JSONB)).table_valued(
            "value"
        )
    else:
        values = func.json_each(models_json).table_valued("key", "value")
    return exists(select(1).select_from(values).where(values.c.value.in_(models)))


def _subagent_belongs_to_selection(table: Any, selected: Select[Any]) -> Any:
    conversation = Conversation.__table__.alias("selected_conversation")
    selected_ids = selected.subquery("selected_conversation_ids")
    selected_conversation = conversation.join(
        selected_ids, conversation.c.id == selected_ids.c.id
    )
    common = and_(
        conversation.c.provider == table.c.provider,
        conversation.c.source_machine == table.c.source_machine,
    )
    parent = exists(
        select(1)
        .select_from(selected_conversation)
        .where(common, conversation.c.external_id == table.c.parent_thread_id)
    )
    child = exists(
        select(1)
        .select_from(selected_conversation)
        .where(common, conversation.c.external_id == table.c.child_thread_id)
    )
    return or_(parent, child)


def _timestamp_conditions(column: Any, window: ExportWindow) -> Any:
    conditions = [column.is_not(None)]
    if window.since is not None:
        conditions.append(column >= canonical_timestamp(window.since))
    if window.until is not None:
        conditions.append(column < canonical_timestamp(window.until))
    return and_(*conditions)


def _parse_bound(value: str | None, *, end: bool) -> datetime | None:
    if value is None:
        return None
    if DATE_VALUE.fullmatch(value):
        try:
            parsed_date = date.fromisoformat(value)
        except ValueError as error:
            raise ValueError("invalid export date") from error
        instant = datetime.combine(parsed_date, time.min, UTC)
        return instant + timedelta(days=1) if end else instant
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("invalid export timestamp") from error
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("export timestamps must include a timezone")
    return instant.astimezone(UTC)


def _utc_iso(value: datetime | None) -> str | None:
    return canonical_timestamp(value) if value is not None else None


def _day_floor(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def _day_ceiling(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    instant = value.astimezone(UTC)
    floor = instant.replace(hour=0, minute=0, second=0, microsecond=0)
    return floor if instant == floor else floor + timedelta(days=1)
