"""Read-only local usage tools for the optional MCP stdio command."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import NullPool

from cli_consumption.adapters.registry import (
    ADAPTER_SPECS,
    SupportStatus,
    TokenSemantics,
    resolve_adapter_spec,
)
from cli_consumption.pricing import bundled_pricing
from cli_consumption.reporting import (
    DATE_VALUE,
    REPORT_TABLES,
    ExportWindow,
    ReportFilters,
    _timestamp_conditions,
)
from cli_consumption.schema import verify_current_database_schema
from cli_consumption.storage import TABLES, Conversation, ToolCall
from cli_consumption.usage_report import (
    BILLING_NOTICE,
    Breakdown,
    TokenCounts,
    UsageQuery,
    _read_snapshot,
    aggregate_usage_on,
)

_MAX_RESULT_BYTES = 16 * 1024
_PUBLIC_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}")
_PUBLIC_MODEL_PREFIXES = frozenset({"anthropic", "google", "openai"})
_PROVIDER_NAMES = frozenset(spec.name for spec in ADAPTER_SPECS)
_PRIVATE_IDENTIFIERS = tuple(
    column
    for table in REPORT_TABLES
    for column in TABLES[table].__table__.columns
    if column.name
    in {
        "id",
        "external_id",
        "parent_thread_id",
        "child_thread_id",
        "content_hash",
        "dedup_key",
    }
)
Dimension = Literal["model", "provider", "project", "day"]


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    provider: Annotated[str, Field(min_length=1, max_length=64)] | None = None

    def filters(self) -> ReportFilters:
        if self.provider is None:
            return ReportFilters()
        spec = resolve_adapter_spec(self.provider)
        if spec is None:
            raise ValueError("unknown_provider")
        return ReportFilters(providers=(spec.name, *spec.aliases))


class _WindowArguments(_Arguments):
    days: Annotated[int, Field(ge=1, le=90)] = 7
    end_date: (
        Annotated[str, Field(pattern=DATE_VALUE.pattern, max_length=10)] | None
    ) = None

    def window(self) -> ExportWindow:
        until = (
            datetime.now(UTC).date() + timedelta(days=1)
            if self.end_date is None
            else date.fromisoformat(self.end_date)
        )
        since = until - timedelta(days=self.days)
        return ExportWindow(
            since=datetime.combine(since, time.min, UTC),
            until=datetime.combine(until, time.min, UTC),
        )


class _TopArguments(_WindowArguments):
    limit: Annotated[int, Field(ge=1, le=50)] = 20


class _BreakdownArguments(_TopArguments):
    by: Dimension


class _Output(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Metrics(_Output):
    conversations: int
    turns: int
    calls: int
    tokens: TokenCounts | None
    cache_rate: float | None
    token_semantics: list[TokenSemantics]
    flags: list[str]
    estimated_cost: float | None
    priced_calls: int
    unpriced_calls: int


class _Pricing(_Output):
    currency: str
    version: str
    effective_date: str
    override_version: None
    basis: str
    notice: str


class _Window(_Output):
    since: str
    until: str


class _WindowResult(_Output):
    share_safe: bool
    window: _Window


class _UsageResult(_WindowResult):
    totals: _Metrics
    pricing: _Pricing
    notice: str


class _UsageRow(_Metrics):
    label: str | None


class _BreakdownResult(_UsageResult):
    by: Dimension
    rows: list[_UsageRow]
    truncated: bool


class _ToolRow(_Output):
    label: str
    calls: int


class _TopResult(_WindowResult):
    rows: list[_ToolRow]
    truncated: bool


class _ProviderRow(_Output):
    provider: str
    support: SupportStatus
    token_semantics: TokenSemantics
    has_data: bool


class _StatusResult(_Output):
    share_safe: bool
    providers: list[_ProviderRow]


_TOOLS: dict[str, tuple[type[_Arguments], type[_Output], str]] = {
    "usage_summary": (
        _WindowArguments,
        _UsageResult,
        "Summarize usage and estimated public list-price cost for a UTC date window.",
    ),
    "usage_by": (
        _BreakdownArguments,
        _BreakdownResult,
        "Group usage and estimated cost by model, provider, project, or UTC day.",
    ),
    "top_tools": (
        _TopArguments,
        _TopResult,
        "Rank tool names by count of timestamped calls.",
    ),
    "provider_status": (
        _Arguments,
        _StatusResult,
        "Show adapter support and whether usage is stored.",
    ),
}


def _error(code: str) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=code)], isError=True
    )


def _is_public_label(dimension: str, label: str) -> bool:
    if label.startswith(f"{dimension}-hidden-"):
        return False
    if dimension == "provider":
        return label in _PROVIDER_NAMES
    if _PUBLIC_LABEL.fullmatch(label):
        return True
    # Pricing's general suffix matching would also accept local paths.
    prefix, _, model = label.partition("/")
    return (
        dimension == "model"
        and prefix in _PUBLIC_MODEL_PREFIXES
        and model in bundled_pricing().index
    )


def _public_labels(
    connection: Connection, dimension: str, labels: list[str | None]
) -> list[str | None]:
    candidates = {
        label
        for label in labels
        if label is not None and _is_public_label(dimension, label)
    }
    if dimension != "provider":
        # A normalized label can repeat a private identifier or digest. Probe just
        # the bounded set of candidate values across the normalized usage tables.
        for column in _PRIVATE_IDENTIFIERS:
            if not candidates:
                break
            candidates.difference_update(
                connection.scalars(
                    select(column).where(column.in_(candidates)).distinct()
                )
            )
    return [
        label if label is None or label in candidates else f"{dimension}-hidden-{rank}"
        for rank, label in enumerate(labels, 1)
    ]


def _providers(connection: Connection, filters: ReportFilters) -> dict[str, Any]:
    providers = filters.providers
    specs = [spec for spec in ADAPTER_SPECS if not providers or spec.name in providers]
    provider = Conversation.__table__.c.provider
    names = {name for spec in specs for name in (spec.name, *spec.aliases)}
    collected = set(
        connection.scalars(select(provider).where(provider.in_(names)).distinct())
    )
    return {
        "providers": [
            {
                "provider": spec.name,
                "support": spec.support,
                "token_semantics": spec.token_semantics,
                "has_data": not collected.isdisjoint((spec.name, *spec.aliases)),
            }
            for spec in specs
        ]
    }


def _top_tools(
    connection: Connection,
    arguments: _TopArguments,
    window: ExportWindow,
    filters: ReportFilters,
    *,
    share_safe: bool,
) -> dict[str, Any]:
    calls = ToolCall.__table__
    tool = calls.c.tool_name
    count = func.count()
    statement = select(tool, count).where(
        _timestamp_conditions(calls.c.timestamp, window)
    )
    if filters.providers:
        conversations = Conversation.__table__
        statement = statement.join(
            conversations, calls.c.conversation_id == conversations.c.id
        ).where(conversations.c.provider.in_(filters.providers))
    rows = connection.execute(
        statement.group_by(tool).order_by(count.desc(), tool).limit(arguments.limit + 1)
    ).all()
    visible = rows[: arguments.limit]
    labels = (
        [f"tool-{i}" for i in range(1, len(visible) + 1)]
        if share_safe
        else _public_labels(connection, "tool", [name for name, _ in visible])
    )
    return {
        "rows": [
            {"label": label, "calls": n}
            for label, (_, n) in zip(labels, visible, strict=True)
        ],
        "truncated": len(rows) > arguments.limit,
    }


def _usage(
    connection: Connection,
    arguments: _WindowArguments,
    window: ExportWindow,
    filters: ReportFilters,
    *,
    share_safe: bool,
) -> dict[str, Any]:
    by = arguments.by if isinstance(arguments, _BreakdownArguments) else None
    pseudonymize = share_safe and by in ("model", "project")
    report = aggregate_usage_on(
        connection,
        UsageQuery(
            window=window,
            filters=filters,
            breakdown=None if by in (None, "day") else Breakdown(by),
            group_periods=by == "day",
            accept_provider_aliases=True,
            share_safe=pseudonymize,
        ),
    )
    payload = {
        "totals": report.totals.to_dict(),
        "pricing": report.pricing.metadata(),
        "notice": BILLING_NOTICE,
    }
    if by is not None and isinstance(arguments, _BreakdownArguments):
        if by == "day":
            groups = [(row.period, row.metrics) for row in report.rows]
        else:
            groups = [
                (row.label, row.metrics)
                for period in report.rows
                for row in period.breakdown
            ]
        visible = groups[: arguments.limit]
        labels = [label for label, _ in visible]
        if by != "day" and not pseudonymize:
            labels = _public_labels(connection, by, labels)
        payload.update(
            by=by,
            rows=[
                {"label": label, **metrics.to_dict()}
                for label, (_, metrics) in zip(labels, visible, strict=True)
            ],
            truncated=len(groups) > arguments.limit,
        )
    return payload


def _call(
    engine: Engine, name: str, arguments: _Arguments, *, share_safe: bool
) -> types.CallToolResult:
    try:
        filters = arguments.filters()
        window = arguments.window() if isinstance(arguments, _WindowArguments) else None
    except (ValueError, OverflowError):
        return _error("invalid_arguments")
    with _read_snapshot(engine) as connection:
        if window is None:
            payload = _providers(connection, filters)
        elif name == "top_tools" and isinstance(arguments, _TopArguments):
            payload = _top_tools(
                connection, arguments, window, filters, share_safe=share_safe
            )
        elif isinstance(arguments, _WindowArguments):
            payload = _usage(
                connection, arguments, window, filters, share_safe=share_safe
            )
        else:
            return _error("invalid_arguments")
    if window is not None:
        payload["window"] = window.metadata(day_precision=True)
    payload["share_safe"] = share_safe
    structured = _TOOLS[name][1].model_validate(payload).model_dump(mode="json")
    result = types.CallToolResult(
        content=[
            types.TextContent(
                type="text",
                text=json.dumps(structured, separators=(",", ":"), allow_nan=False),
            )
        ],
        structuredContent=structured,
    )
    if (
        len(result.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8"))
        > _MAX_RESULT_BYTES
    ):
        return _error("result_limit_exceeded")
    return result


async def _serve(engine: Engine, *, share_safe: bool) -> None:
    server = Server("cli-consumption")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=name,
                description=description,
                inputSchema=arguments.model_json_schema(),
                outputSchema=output.model_json_schema(),
                annotations=types.ToolAnnotations(
                    readOnlyHint=True, destructiveHint=False, openWorldHint=False
                ),
            )
            for name, (arguments, output, description) in _TOOLS.items()
        ]

    # Use strict validation here because the SDK's error messages can echo inputs.
    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        tool = _TOOLS.get(name)
        if tool is None:
            return _error("unknown_tool")
        try:
            parsed = tool[0].model_validate(arguments)
        except ValidationError:
            return _error("invalid_arguments")
        try:
            return await asyncio.get_running_loop().run_in_executor(
                executor, partial(_call, engine, name, parsed, share_safe=share_safe)
            )
        except Exception:
            return _error("query_unavailable")

    # Cancellation of a client request must not let the next SQL query start before
    # the existing query has released its SQLite snapshot.
    with ThreadPoolExecutor(max_workers=1) as executor:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())


def run_mcp(database: str, *, share_safe: bool) -> None:
    """Open only a current SQLite file and run the SDK with private diagnostics."""
    if "://" in database or database.startswith("file:"):
        raise ValueError("expected a SQLite path")
    path = Path(database).expanduser().absolute()
    if not path.is_file():
        raise ValueError("expected an existing file")
    uri = f"{path.as_uri()}?mode=ro"

    def connect() -> sqlite3.Connection:
        return sqlite3.connect(uri, uri=True)

    engine = create_engine("sqlite://", creator=connect, poolclass=NullPool)
    previous_log_threshold = logging.root.manager.disable
    # SDK transport and protocol validation can log raw request data.
    logging.disable(logging.CRITICAL)
    try:
        with _read_snapshot(engine) as connection:
            verify_current_database_schema(connection)
        asyncio.run(_serve(engine, share_safe=share_safe))
    finally:
        logging.disable(previous_log_threshold)
        engine.dispose()
