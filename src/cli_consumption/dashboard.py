from __future__ import annotations

import errno
import json
import math
import os
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache
from html import escape
from importlib.resources import files
from itertools import chain
from pathlib import Path
from typing import Any, Literal, TextIO

from sqlalchemy import exists, func, select
from sqlalchemy.engine import Connection, Engine

from cli_consumption.adapters.registry import ADAPTER_SPECS, USAGE_SIGNALS
from cli_consumption.dashboard_layouts import (
    DEFAULT_DASHBOARD_LAYOUT_V1,
    DashboardLayoutV1,
    revalidate_dashboard_layout,
)
from cli_consumption.dashboard_limits import (
    MAX_DASHBOARD_ESTIMATED_BYTES as MAX_DASHBOARD_ESTIMATED_BYTES,
)
from cli_consumption.dashboard_limits import (
    MAX_DASHBOARD_INDEX_BYTES as MAX_DASHBOARD_INDEX_BYTES,
)
from cli_consumption.dashboard_limits import (
    MAX_DASHBOARD_RECORDS as MAX_DASHBOARD_RECORDS,
)
from cli_consumption.pricing import (
    RATE_NAMES,
    ModelPrice,
    PriceTable,
    Rates,
    bundled_pricing,
    estimate_stored_call,
)
from cli_consumption.reporting import (
    ExportWindow,
    ReportEstimate,
    ReportFilters,
    _timestamp_conditions,
    estimate_report,
    iter_report_rows,
    report_statement,
)
from cli_consumption.reporting import report_snapshot as _dashboard_snapshot
from cli_consumption.storage import (
    ContextSample,
    Conversation,
    ModelCall,
    ToolCall,
    Turn,
    initialize_database,
)
from cli_consumption.timestamps import canonical_timestamp

# Terminal outcomes are available through the authorized aggregate only.
_DASHBOARD_USAGE_SIGNALS = tuple(
    signal for signal in USAGE_SIGNALS if signal != "toolOutcomes"
)

TOKEN_FIELDS = (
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
DASHBOARD_CONTRACT_VERSION = 1
MAX_DASHBOARD_QUOTA_ROWS = 100
MAX_DASHBOARD_QUOTA_SCAN_ROWS = 250_000
MAX_DASHBOARD_HTML_BYTES = 128 * 1024 * 1024
PY_OBJECT_ALIGNMENT = 8
PY_STRING_BASE_BYTES = 72
PY_INTEGER_BYTES = 32
PY_TUPLE_3_BYTES = 88
PY_MAPPING_ENTRY_BYTES = 160
PY_SET_ENTRY_BYTES = 128
PY_SORTED_REFERENCE_BYTES = 16
PY_CONTEXT_BASE_BYTES = 1_024
PY_CONVERSATION_COST_BYTES = 256
PY_ROUTING_PRICE_BYTES = 2_048
DASHBOARD_SECTIONS = (
    ("conversations", "conversations"),
    ("turns", "turns"),
    ("model_calls", "modelCalls"),
    ("tool_calls", "toolCalls"),
    ("work_items", "workItems"),
    ("context_samples", "contextSamples"),
    ("turn_settings", "turnSettings"),
    ("compaction_events", "compactions"),
    ("subagents", "subagents"),
    ("ingestion_runs", "ingestionRuns"),
)


@cache
def _react_dashboard_script() -> str:
    """Load the production React runtime embedded in offline exports."""
    return (
        files("cli_consumption")
        .joinpath("dashboard_react.js")
        .read_text(encoding="utf-8")
    )


@cache
def _react_dashboard_styles() -> str:
    """Load the compiled Tailwind stylesheet embedded in offline exports."""
    return (
        files("cli_consumption")
        .joinpath("dashboard_react.css")
        .read_text(encoding="utf-8")
    )


@cache
def _font_license_notice() -> str:
    """Load and HTML-escape the bundled Martian Mono OFL notice without network URLs."""
    license_text = (
        files("cli_consumption")
        .joinpath("MARTIAN_MONO_FONT_LICENSE.txt")
        .read_text(encoding="utf-8")
    )
    return escape(
        license_text.replace("https://", "").replace("http://", ""), quote=False
    )


class DashboardLimitError(RuntimeError):
    """A privacy-safe dashboard generation limit failure."""


def generate_dashboard(
    engine: Engine,
    output: Path,
    *,
    share_safe: bool = False,
    window: ExportWindow | None = None,
    filters: ReportFilters | None = None,
    timeout_seconds: float | None = None,
    layout: DashboardLayoutV1 | None = None,
    theme: Literal["dark", "light"] | None = None,
    pricing: PriceTable | None = None,
    include_quota: bool = True,
) -> None:
    if theme not in (None, "dark", "light"):
        raise ValueError("invalid_dashboard_theme")
    validated_layout = revalidate_dashboard_layout(
        DEFAULT_DASHBOARD_LAYOUT_V1 if layout is None else layout
    )
    initialize_database(engine)
    with _dashboard_snapshot(engine, timeout_seconds=timeout_seconds) as connection:
        _enforce_estimate(_estimate_selection(connection, window, filters))
        context = _dashboard_context(
            connection,
            share_safe=share_safe,
            window=window or ExportWindow(),
            filters=filters or ReportFilters(),
            pricing=pricing,
            insight_signals=True,
            quota_snapshot=include_quota
            and any(
                widget.type == "quota-windows" for widget in validated_layout.widgets
            ),
        )
        _atomic_write(
            output,
            lambda handle: _stream_dashboard(
                handle,
                connection,
                context,
                validated_layout,
                theme,
            ),
        )


def build_dashboard_dataset(
    engine: Engine,
    *,
    share_safe: bool = False,
    window: ExportWindow | None = None,
    filters: ReportFilters | None = None,
    timeout_seconds: float | None = None,
    pricing: PriceTable | None = None,
    include_quota: bool = True,
) -> dict[str, Any]:
    """Build one bounded dashboard dataset from a coherent database snapshot."""
    initialize_database(engine)
    active_window = window or ExportWindow()
    active_filters = filters or ReportFilters()
    with _dashboard_snapshot(engine, timeout_seconds=timeout_seconds) as connection:
        _enforce_estimate(
            _estimate_selection(connection, active_window, active_filters)
        )
        return _dashboard_payload(
            engine,
            share_safe=share_safe,
            window=active_window,
            filters=active_filters,
            pricing=pricing,
            insight_signals=True,
            quota_snapshot=include_quota,
            _connection=connection,
        )


@contextmanager
def dashboard_dataset_snapshot(
    engine: Engine,
    *,
    share_safe: bool = False,
    window: ExportWindow | None = None,
    filters: ReportFilters | None = None,
    pricing: PriceTable | None = None,
) -> Iterator[tuple[dict[str, Any], Connection]]:
    """Yield one bounded dataset and the snapshot connection that produced it.

    Callers that derive more values from the same selection, such as the usage
    insights report, read them on this connection so every value is coherent.
    """
    initialize_database(engine)
    active_window = window or ExportWindow()
    active_filters = filters or ReportFilters()
    with _dashboard_snapshot(engine) as connection:
        _enforce_estimate(
            _estimate_selection(connection, active_window, active_filters)
        )
        yield (
            _dashboard_payload(
                engine,
                share_safe=share_safe,
                window=active_window,
                filters=active_filters,
                pricing=pricing,
                insight_signals=True,
                _connection=connection,
            ),
            connection,
        )


def _preflight_dashboard(
    engine: Engine,
    *,
    window: ExportWindow | None = None,
    filters: ReportFilters | None = None,
) -> None:
    initialize_database(engine)
    with _dashboard_snapshot(engine) as connection:
        estimate = _estimate_selection(connection, window, filters)
    _enforce_estimate(estimate)


def _estimate_selection(
    connection: Connection,
    window: ExportWindow | None,
    filters: ReportFilters | None,
) -> ReportEstimate:
    if filters is None or filters == ReportFilters():
        return estimate_report(connection, window)
    return estimate_report(connection, window, filters=filters)


def _enforce_estimate(estimate: ReportEstimate) -> None:
    if estimate.records > MAX_DASHBOARD_RECORDS:
        raise DashboardLimitError("dashboard_record_limit_exceeded")
    if estimate.scalar_bytes > MAX_DASHBOARD_ESTIMATED_BYTES:
        raise DashboardLimitError("dashboard_estimated_size_limit_exceeded")


def _atomic_write(output: Path, writer: Callable[[Any], None]) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=output.parent,
            prefix=f".{output.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            writer(handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, output)
        _fsync_directory(output.parent)
    except BaseException:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise


def _atomic_write_text(output: Path, content: str) -> None:
    def write(handle: TextIO) -> None:
        handle.write(content)

    _atomic_write(output, write)


def _fsync_directory(directory: Path) -> None:
    directory_flag = getattr(os, "O_DIRECTORY", None)
    if directory_flag is None:
        return
    try:
        descriptor = os.open(directory, os.O_RDONLY | directory_flag)
    except OSError as error:
        if error.errno in {errno.EINVAL, errno.ENOTSUP}:
            return
        raise
    try:
        os.fsync(descriptor)
    except OSError as error:
        if error.errno not in {errno.EINVAL, errno.ENOTSUP}:
            raise
    finally:
        os.close(descriptor)


@dataclass(frozen=True, slots=True)
class _DashboardContext:
    window: ExportWindow
    filters: ReportFilters
    share_safe: bool
    conversation_keys: dict[str, int]
    external_keys: dict[tuple[str, str, str], int]
    turn_keys: dict[str, int]
    projects: dict[str, str]
    machines: dict[str, str]
    models: dict[str, str]
    roles: dict[str, str]
    token_semantics: dict[str, str]
    pricing: PriceTable
    # Token semantics of each selected conversation, indexed by conversation key.
    conversation_semantics: list[str] = field(default_factory=list)
    conversation_costs: dict[int, _ConversationCost] = field(default_factory=dict)
    # Selected providers that record each usage-insight signal anywhere in storage.
    insight_signals: dict[str, list[str]] = field(default_factory=dict)
    routing_prices: dict[str, dict[str, Any]] | None = None
    bounded_routing: bool = False
    quota_snapshot: dict[str, Any] | None = None


@dataclass(slots=True)
class _ConversationCost:
    """Estimated cost of one conversation's deduplicated calls (ADR 0008)."""

    amount: Decimal = Decimal(0)
    priced: int = 0
    unpriced: int = 0


class _IndexBudget:
    def __init__(self) -> None:
        self.used = PY_CONTEXT_BASE_BYTES

    def _add(self, size: int) -> None:
        self.used += size
        if self.used > MAX_DASHBOARD_INDEX_BYTES:
            raise DashboardLimitError("dashboard_index_limit_exceeded")

    def charge_conversation(
        self,
        identifier: str,
        external: tuple[str, str, str],
    ) -> None:
        self._add(
            PY_MAPPING_ENTRY_BYTES
            + _python_string_size(identifier)
            + PY_INTEGER_BYTES
            + PY_MAPPING_ENTRY_BYTES
            + PY_TUPLE_3_BYTES
            + sum(_python_string_size(value) for value in external)
        )

    def charge_turn(self, identifier: str) -> None:
        self._add(
            PY_MAPPING_ENTRY_BYTES + _python_string_size(identifier) + PY_INTEGER_BYTES
        )

    def charge_alias(self, source: str, alias: str) -> None:
        self._add(
            PY_MAPPING_ENTRY_BYTES
            + _python_string_size(source)
            + _python_string_size(alias)
        )

    def charge_model_candidate(self, value: str) -> None:
        self._add(PY_SET_ENTRY_BYTES + _python_string_size(value))

    def charge_model_sort(self, entries: int) -> None:
        self._add(entries * PY_SORTED_REFERENCE_BYTES)

    def charge_model_alias(self, alias: str) -> None:
        self._add(PY_MAPPING_ENTRY_BYTES + _python_string_size(alias))

    def charge_token_semantics(self, entries: int) -> None:
        self._add(entries * PY_MAPPING_ENTRY_BYTES)

    def charge_conversation_semantics(self) -> None:
        # One list slot, with headroom for over-allocation; the strings are shared.
        self._add(PY_SORTED_REFERENCE_BYTES)

    def charge_conversation_cost(self) -> None:
        # Mapping entry and integer key plus one slotted object, Decimal, two ints.
        self._add(
            PY_MAPPING_ENTRY_BYTES + PY_INTEGER_BYTES + PY_CONVERSATION_COST_BYTES
        )

    def charge_routing_price(self, label: str, encoded_bytes: int) -> None:
        # Account for the nested objects and repeated rate text under observed aliases.
        self._add(PY_ROUTING_PRICE_BYTES + _python_string_size(label) + encoded_bytes)


def _python_string_size(value: str) -> int:
    raw = PY_STRING_BASE_BYTES + len(value.encode("utf-8"))
    return (raw + PY_OBJECT_ALIGNMENT - 1) // PY_OBJECT_ALIGNMENT * PY_OBJECT_ALIGNMENT


def _dashboard_context(
    connection: Connection,
    *,
    share_safe: bool,
    window: ExportWindow,
    filters: ReportFilters,
    pricing: PriceTable | None = None,
    insight_signals: bool = False,
    quota_snapshot: bool = False,
) -> _DashboardContext:
    budget = _IndexBudget()
    token_semantics: dict[str, str] = {
        spec.name: spec.token_semantics for spec in ADAPTER_SPECS
    }
    budget.charge_token_semantics(len(token_semantics))
    conversation_semantics: list[str] = []
    conversation_keys: dict[str, int] = {}
    external_keys: dict[tuple[str, str, str], int] = {}
    turn_keys: dict[str, int] = {}
    model_names: set[str] = set()
    providers: set[str] = set()

    for index, row in enumerate(
        iter_report_rows(connection, "conversations", window, filters=filters)
    ):
        identifier = str(row["id"])
        external = (
            str(row["provider"]),
            str(row["source_machine"]),
            str(row["external_id"]),
        )
        budget.charge_conversation(identifier, external)
        budget.charge_conversation_semantics()
        conversation_keys[identifier] = index
        external_keys[external] = index
        conversation_semantics.append(
            token_semantics.get(str(row["provider"]), "unavailable")
        )
        providers.add(str(row["provider"]))
        if share_safe:
            for model in json.loads(row["models_json"]):
                _add_bounded_model(model_names, str(model), budget)
    for index, row in enumerate(
        iter_report_rows(connection, "turns", window, filters=filters)
    ):
        identifier = str(row["id"])
        budget.charge_turn(identifier)
        turn_keys[identifier] = index
    if share_safe:
        for model in _distinct_report_values(
            connection, "model_calls", "model", window, filters
        ):
            _add_bounded_model(model_names, model, budget)
        for model in _distinct_report_values(
            connection, "turn_settings", "model", window, filters
        ):
            _add_bounded_model(model_names, model, budget)
    prices = pricing or bundled_pricing()
    routing_prices = None
    bounded_routing = False
    if insight_signals and not share_safe:
        # An overlapping conversation can contain calls outside the export window.
        bounded_routing = prices is not bundled_pricing() and window.bounded
        routing_prices = _routing_prices(
            prices,
            _distinct_report_values(
                connection,
                "model_calls",
                "model",
                window,
                filters,
                bounded_routing=bounded_routing,
            ),
            budget,
        )
    conversation_costs = _conversation_costs(
        connection,
        window,
        filters,
        prices,
        conversation_keys,
        conversation_semantics,
        budget,
    )
    return _DashboardContext(
        window=window,
        filters=filters,
        share_safe=share_safe,
        conversation_keys=conversation_keys,
        external_keys=external_keys,
        turn_keys=turn_keys,
        projects=(
            _distinct_aliases(
                connection,
                "conversations",
                "project",
                "project",
                window,
                filters,
                budget,
            )
            if share_safe
            else {}
        ),
        machines=(
            _distinct_aliases(
                connection,
                "conversations",
                "source_machine",
                "machine",
                window,
                filters,
                budget,
            )
            if share_safe
            else {}
        ),
        models=_model_aliases(model_names, budget) if share_safe else {},
        roles=(
            _distinct_aliases(
                connection,
                "subagents",
                "agent_role",
                "role",
                window,
                filters,
                budget,
                normalize_empty="unspecified",
            )
            if share_safe
            else {}
        ),
        token_semantics=token_semantics,
        pricing=prices,
        routing_prices=routing_prices,
        bounded_routing=bounded_routing,
        conversation_semantics=conversation_semantics,
        conversation_costs=conversation_costs,
        insight_signals=(
            _insight_signals(connection, providers, share_safe=share_safe)
            if insight_signals
            else {}
        ),
        quota_snapshot=(
            _quota_snapshot(connection, window, filters)
            if quota_snapshot and not share_safe
            else None
        ),
    )


def _quota_snapshot(
    connection: Connection, window: ExportWindow, filters: ReportFilters
) -> dict[str, Any] | None:
    from cli_consumption.block_report import BlockScanLimitError, active_blocks_on

    # Quotas and local rates apply to a whole provider/machine scope.
    if filters.projects or filters.models:
        return None
    instant = datetime.now(UTC)
    if window.until is not None and window.until <= instant:
        if window.until == datetime.min.replace(tzinfo=UTC):
            return None
        instant = window.until.astimezone(UTC) - timedelta(microseconds=1)
    if window.since is not None and window.since > instant:
        return None
    try:
        blocks = active_blocks_on(
            connection, filters, instant, scan_limit=MAX_DASHBOARD_QUOTA_SCAN_ROWS
        )
    except BlockScanLimitError:
        return {
            "asOf": canonical_timestamp(instant),
            "truncated": False,
            "rows": [],
            "scanLimited": True,
        }
    if not blocks:
        return None
    return {
        "asOf": canonical_timestamp(instant),
        "truncated": len(blocks) > MAX_DASHBOARD_QUOTA_ROWS,
        "rows": [
            {
                "provider": block["provider"],
                "machine": block["machine"],
                "kind": block["kind"],
                "window": block.get("window"),
                "windowMinutes": block["window_minutes"],
                "startedAt": block["started_at"],
                "endsAt": block["ends_at"],
                "usedPercent": block.get("used_percent"),
                "tokensPerMinute": block["tokens_per_minute"],
                # The terminal reports the observation instant when already at 100%.
                "projectedExhaustionAt": (
                    None
                    if block.get("used_percent") == 100
                    else block.get("projected_exhaustion_at")
                ),
            }
            for block in blocks[:MAX_DASHBOARD_QUOTA_ROWS]
        ],
    }


# Token semantics whose cached-input counts are measured (mirrors packages/analytics).
INSIGHT_MEASURED_SEMANTICS = frozenset(
    {"additive", "conversation-aggregate", "context-snapshot"}
)


def _insight_signals(
    connection: Connection,
    providers: set[str],
    *,
    share_safe: bool,
) -> dict[str, list[str]]:
    """Return coverage for the selected providers.

    The five declared signals use static adapter capabilities. Context samples
    and turn-attached tools still use whole-store evidence.
    """
    specs = sorted(
        (spec for spec in ADAPTER_SPECS if spec.name in providers),
        key=lambda spec: spec.name,
    )
    signals: dict[str, list[str]] = {
        signal: [spec.name for spec in specs if signal in spec.usage_signals]
        for signal in _DASHBOARD_USAGE_SIGNALS
    }

    def observed(model: Any, *conditions: Any) -> list[str]:
        return [
            provider
            for provider in sorted(providers)
            if connection.scalar(
                select(
                    exists().where(
                        model.conversation_id == Conversation.id,
                        Conversation.provider == provider,
                        *conditions,
                    )
                )
            )
        ]

    signals["pressure"] = observed(ContextSample)
    signals["toolRuns"] = (
        [] if share_safe else observed(ToolCall, ToolCall.turn_id.is_not(None))
    )
    return signals


def _conversation_costs(
    connection: Connection,
    window: ExportWindow,
    filters: ReportFilters,
    prices: PriceTable,
    conversation_keys: dict[str, int],
    conversation_semantics: list[str],
    budget: _IndexBudget,
) -> dict[int, _ConversationCost]:
    """Sum each conversation's priced calls; unpriced calls are counted, never 0."""
    costs: dict[int, _ConversationCost] = {}
    for row in iter_report_rows(
        connection, "model_calls", window, filters=filters, include_unreported=True
    ):
        key = conversation_keys.get(str(row["conversation_id"]))
        if key is None:
            continue
        totals = costs.get(key)
        if totals is None:
            budget.charge_conversation_cost()
            totals = costs[key] = _ConversationCost()
        cost = estimate_stored_call(prices, conversation_semantics[key], row)
        if cost is None:
            totals.unpriced += 1
        else:
            totals.priced += 1
            totals.amount += cost
    return costs


def pricing_metadata(prices: PriceTable) -> dict[str, Any]:
    """Describe the prices behind every dashboard estimate (no label or path)."""
    return {
        "currency": prices.currency,
        "version": prices.version,
        "effectiveDate": prices.effective_date.isoformat(),
        "overrideVersion": prices.override_version,
    }


def _cost_value(amount: Decimal | None) -> float | None:
    return None if amount is None else float(amount)


@dataclass(frozen=True, slots=True)
class ShareSafeLabels:
    """Share-safe pseudonyms for one report selection."""

    projects: dict[str, str]
    machines: dict[str, str]
    models: dict[str, str]


def share_safe_labels(
    connection: Connection,
    *,
    window: ExportWindow,
    filters: ReportFilters,
) -> ShareSafeLabels:
    """Return the project, machine, and model aliases of a share-safe dashboard.

    The aliases are derived from the same selection, ordering, and memory budget as
    ``_dashboard_context``, so other share-safe outputs pseudonymize every label
    exactly like the dashboard generated for the same window and filters.
    """
    budget = _IndexBudget()
    model_names: set[str] = set()
    for row in iter_report_rows(connection, "conversations", window, filters=filters):
        for model in json.loads(row["models_json"]):
            _add_bounded_model(model_names, str(model), budget)
    for table_name in ("model_calls", "turn_settings"):
        for model in _distinct_report_values(
            connection, table_name, "model", window, filters
        ):
            _add_bounded_model(model_names, model, budget)
    return ShareSafeLabels(
        projects=_distinct_aliases(
            connection, "conversations", "project", "project", window, filters, budget
        ),
        machines=_distinct_aliases(
            connection,
            "conversations",
            "source_machine",
            "machine",
            window,
            filters,
            budget,
        ),
        models=_model_aliases(model_names, budget),
    )


def _add_bounded_model(values: set[str], value: str, budget: _IndexBudget) -> None:
    if value not in values:
        budget.charge_model_candidate(value)
        values.add(value)


def _distinct_report_values(
    connection: Connection,
    table_name: str,
    column_name: str,
    window: ExportWindow,
    filters: ReportFilters,
    *,
    bounded_routing: bool = False,
) -> Iterator[str]:
    selected = (
        report_statement(connection, table_name, window, filters=filters)
        .order_by(None)
        .subquery()
    )
    column = selected.c[column_name]
    statement = select(column).where(column.is_not(None)).distinct().order_by(column)
    if bounded_routing:
        statement = statement.where(_routing_call_in_window(selected, window))
    result = connection.execution_options(stream_results=True, yield_per=1_000).execute(
        statement
    )
    for value in result.scalars().yield_per(1_000):
        yield str(value)


def _routing_call_in_window(calls: Any, window: ExportWindow) -> Any:
    turn = Turn.__table__
    turn_start = select(turn.c.started_at).where(turn.c.id == calls.c.turn_id)
    timestamp = func.coalesce(calls.c.timestamp, turn_start.scalar_subquery())
    return _timestamp_conditions(timestamp, window)


def _dashboard_rows(
    connection: Connection, table_name: str, context: _DashboardContext
) -> Iterator[dict[str, Any]]:
    model_calls = table_name == "model_calls"
    if not model_calls or not context.bounded_routing:
        yield from iter_report_rows(
            connection,
            table_name,
            context.window,
            filters=context.filters,
            include_unreported=model_calls,
        )
        return

    statement = report_statement(
        connection,
        table_name,
        context.window,
        filters=context.filters,
        include_unreported=True,
    ).add_columns(
        _routing_call_in_window(ModelCall.__table__, context.window).label(
            "routing_in_window"
        )
    )
    result = connection.execution_options(stream_results=True, yield_per=1_000).execute(
        statement
    )
    for row in result.mappings().yield_per(1_000):
        yield dict(row)


def _distinct_aliases(
    connection: Connection,
    table_name: str,
    column_name: str,
    prefix: str,
    window: ExportWindow,
    filters: ReportFilters,
    budget: _IndexBudget,
    *,
    normalize_empty: str | None = None,
) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for source in _distinct_report_values(
        connection, table_name, column_name, window, filters
    ):
        normalized = source or normalize_empty
        if normalized is None or normalized in aliases:
            continue
        alias = f"{prefix}-{len(aliases) + 1}"
        budget.charge_alias(normalized, alias)
        aliases[normalized] = alias
    return aliases


def _model_aliases(values: set[str], budget: _IndexBudget) -> dict[str, str]:
    aliases: dict[str, str] = {}
    budget.charge_model_sort(len(values))
    for source in sorted(values):
        alias = f"model-{len(aliases) + 1}"
        budget.charge_model_alias(alias)
        aliases[source] = alias
    return aliases


def _dashboard_payload(
    engine: Engine,
    *,
    share_safe: bool = False,
    window: ExportWindow | None = None,
    filters: ReportFilters | None = None,
    pricing: PriceTable | None = None,
    insight_signals: bool = False,
    quota_snapshot: bool = False,
    _connection: Connection | None = None,
) -> dict[str, Any]:
    """Materialize a small payload for tests and direct library callers.

    ``insight_signals`` adds the whole-store usage-insight evidence; only outputs
    that render the indicators request it, because its probes span all history.
    """
    active_window = window or ExportWindow()
    if _connection is None:
        initialize_database(engine)
        with _dashboard_snapshot(engine) as connection:
            return _dashboard_payload(
                engine,
                share_safe=share_safe,
                window=active_window,
                filters=filters,
                pricing=pricing,
                insight_signals=insight_signals,
                quota_snapshot=quota_snapshot,
                _connection=connection,
            )
    context = _dashboard_context(
        _connection,
        share_safe=share_safe,
        window=active_window,
        filters=filters or ReportFilters(),
        pricing=pricing,
        insight_signals=insight_signals,
        quota_snapshot=quota_snapshot,
    )
    payload: dict[str, Any] = {
        "contractVersion": DASHBOARD_CONTRACT_VERSION,
        "meta": _dashboard_metadata(context),
    }
    for table_name, section_name in DASHBOARD_SECTIONS:
        payload[section_name] = [
            _transform_row(table_name, row, context)
            for row in _dashboard_rows(_connection, table_name, context)
        ]
    return payload


class _BudgetedWriter:
    def __init__(self, handle: TextIO) -> None:
        self.handle = handle
        self.written = 0

    def write(self, value: str) -> None:
        size = len(value.encode("utf-8"))
        if self.written + size > MAX_DASHBOARD_HTML_BYTES:
            raise DashboardLimitError("dashboard_html_limit_exceeded")
        self.handle.write(value)
        self.written += size


def _stream_dashboard(
    handle: TextIO,
    connection: Connection,
    context: _DashboardContext,
    layout: DashboardLayoutV1,
    theme: Literal["dark", "light"] | None,
) -> None:
    prefix, suffix = _react_document_parts()
    writer = _BudgetedWriter(handle)
    writer.write(prefix)
    writer.write(f'{{"contractVersion":{DASHBOARD_CONTRACT_VERSION},"meta":')
    writer.write(_encode_json(_dashboard_metadata(context)))
    for table_name, section_name in DASHBOARD_SECTIONS:
        writer.write(f',"{section_name}":[')
        first = True
        for row in _dashboard_rows(connection, table_name, context):
            encoded = _encode_json(_transform_row(table_name, row, context))
            if not first:
                writer.write(",")
            writer.write(encoded)
            first = False
        writer.write("]")
    writer.write("}")
    writer.write(";globalThis.__CLI_CONSUMPTION_LAYOUT__=")
    writer.write(_encode_json(layout.model_dump(mode="json")))
    writer.write(";globalThis.__CLI_CONSUMPTION_THEME__=")
    writer.write(_encode_json(theme))
    writer.write(suffix)


def _react_document_parts() -> tuple[str, str]:
    marker = "__CLI_CONSUMPTION_STREAMED_PAYLOAD__"
    document = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; font-src data:; img-src data:; connect-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'">
  <title>CLI Consumption</title>
  <script id="font-license" type="text/plain">{_font_license_notice()}</script>
  <style>{_react_dashboard_styles()}</style>
</head>
<body>
  <div id="root"></div>
  <script>globalThis.__CLI_CONSUMPTION_DATASET__={marker};</script>
  <script>{_react_dashboard_script()}</script>
</body>
</html>"""
    prefix, separator, suffix = document.partition(marker)
    if not separator:
        raise RuntimeError("dashboard_template_marker_missing")
    return prefix, suffix


def _encode_json(value: Any) -> str:
    encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=True)
    return (
        encoded.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    )


def _dashboard_metadata(context: _DashboardContext) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "shareSafe": context.share_safe,
        "pricing": pricing_metadata(context.pricing),
    }
    if context.window.bounded:
        metadata["exportWindow"] = context.window.metadata(
            day_precision=context.share_safe
        )
    if context.routing_prices is not None:
        metadata["routingPrices"] = context.routing_prices
    if context.quota_snapshot is not None:
        metadata["quotaSnapshot"] = context.quota_snapshot
    if context.insight_signals:
        # Version 1 consumers also read the combined coverage under insightSignals.
        metadata["insightSignals"] = context.insight_signals
        metadata["usageSignalCapabilities"] = {
            signal: context.insight_signals[signal]
            for signal in _DASHBOARD_USAGE_SIGNALS
        }
    if context.filters.models:
        # The SQL filter keeps whole conversations; the offline dashboard opens on
        # the selected model so its token and cost totals match the source view.
        metadata["selectedModels"] = sorted(
            {
                context.models.get(model, "model-unmapped")
                if context.share_safe
                else model
                for model in context.filters.models
            }
        )
    return metadata


def _routing_prices(
    prices: PriceTable, observed: Iterable[str], budget: _IndexBudget
) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    encoded: dict[int, tuple[dict[str, Any], int]] = {}
    # Keep public targets available at bundled prices. Only observed labels may
    # replace those entries with local rates.
    published = (
        (label, price)
        for label, price in bundled_pricing().models.items()
        if label in prices.models
    )
    for label, price in chain(
        published,
        ((label, prices.resolve(label)) for label in observed),
    ):
        if price is None:
            continue
        key = id(price)
        if key not in encoded:
            entry = _routing_price(price)
            encoded[key] = (entry, len(_encode_json(entry)))
        entry, size = encoded[key]
        if entries.get(label) is entry:
            continue
        budget.charge_routing_price(label, size)
        entries[label] = entry
    return entries


def _routing_price(price: ModelPrice) -> dict[str, Any]:
    # Keep only numeric rates and the tier boundary, without the canonical ID,
    # provider alias index, source metadata or override file path.
    def rates(value: Rates) -> dict[str, str | None]:
        result: dict[str, str | None] = {}
        for name in RATE_NAMES:
            rate: Decimal | None = getattr(value, name)
            if rate is None:
                result[name] = None
            else:
                result[name] = str(rate or Decimal(0))
        return result

    tier = price.long_context
    return {
        "rates": rates(price.rates),
        "longContext": None
        if tier is None
        else {
            "aboveInputTokens": tier.above_input_tokens,
            "rates": None if tier.rates is None else rates(tier.rates),
        },
    }


def _transform_row(
    table_name: str,
    row: dict[str, Any],
    context: _DashboardContext,
) -> dict[str, Any]:
    def timestamp(value: Any) -> Any:
        return _round_timestamp(value) if context.share_safe else value

    def epoch(value: Any) -> Any:
        return _round_epoch_day(value) if context.share_safe else value

    def tool(value: Any) -> Any:
        if not context.share_safe or value is None:
            return value
        return _tool_category(str(value))

    def alias(mapping: dict[str, str], value: Any, prefix: str) -> str:
        text = str(value)
        if not context.share_safe:
            return text
        return mapping.get(text, f"{prefix}-unmapped")

    def tokens() -> dict[str, int]:
        return {field: int(row[field]) for field in TOKEN_FIELDS}

    if table_name == "conversations":
        key = context.conversation_keys[str(row["id"])]
        cost = context.conversation_costs.get(key)
        return {
            "key": key,
            "provider": row["provider"],
            "tokenSemantics": context.token_semantics.get(
                str(row["provider"]), "unavailable"
            ),
            "machine": alias(context.machines, row["source_machine"], "machine"),
            "project": alias(context.projects, row["project"], "project"),
            "startedAt": timestamp(row["started_at"]),
            "endedAt": timestamp(row["ended_at"]),
            "durationSeconds": row["duration_seconds"],
            "models": [
                alias(context.models, model, "model")
                for model in json.loads(row["models_json"])
            ],
            "turns": row["iterations"],
            "modelCalls": row["model_calls"],
            "toolCalls": row["tool_calls"],
            "compactions": row["compactions"],
            **tokens(),
            "estimatedCost": _cost_value(
                cost.amount if cost is not None and cost.priced else None
            ),
            "pricedCalls": 0 if cost is None else cost.priced,
            "unpricedCalls": 0 if cost is None else cost.unpriced,
        }
    conversation_key = context.conversation_keys.get(str(row.get("conversation_id")))
    turn_key = context.turn_keys.get(str(row.get("turn_id")))
    if table_name == "turns":
        return {
            "key": context.turn_keys[str(row["id"])],
            "conversationKey": conversation_key,
            "startedAt": timestamp(row["started_at"]),
            "endedAt": timestamp(row["ended_at"]),
            "status": row["status"],
            "durationMs": row["duration_ms"],
            "ttftMs": row["time_to_first_token_ms"],
            "modelCalls": row["model_calls"],
            "toolCalls": row["tool_calls"],
            **tokens(),
        }
    if table_name == "model_calls":
        semantics = (
            "unavailable"
            if conversation_key is None
            else context.conversation_semantics[conversation_key]
        )
        cost = estimate_stored_call(context.pricing, semantics, row)
        one_hour = row.get("cache_write_1h_input_tokens")
        expose_split = (
            context.routing_prices is not None
            and cost is not None
            and bool(one_hour)
            and (not context.bounded_routing or row["routing_in_window"])
        )
        return {
            "conversationKey": conversation_key,
            "turnKey": turn_key,
            "timestamp": timestamp(row["timestamp"]),
            "model": alias(context.models, row["model"], "model"),
            **tokens(),
            # Priced from the real model name before share-safe pseudonymization.
            "estimatedCost": _cost_value(cost),
            **({"routingCacheWrite1h": one_hour} if expose_split else {}),
        }
    if table_name == "tool_calls":
        return {
            "conversationKey": conversation_key,
            "turnKey": turn_key,
            "sequence": row["sequence"],
            "timestamp": timestamp(row["timestamp"]),
            "tool": tool(row["tool_name"]),
        }
    if table_name == "work_items":
        return {
            "conversationKey": conversation_key,
            "turnKey": turn_key,
            "kind": row["kind"],
            "tool": tool(row["tool_name"]),
            "startedAtMs": epoch(row["started_at_ms"]),
            "durationMs": row["duration_ms"],
            "status": row["status"],
        }
    if table_name == "context_samples":
        return {
            "conversationKey": conversation_key,
            "turnKey": turn_key,
            "timestamp": timestamp(row["timestamp"]),
            "inputTokens": row["input_tokens"],
            "contextWindowTokens": row["context_window_tokens"],
        }
    if table_name == "turn_settings":
        return {
            "conversationKey": conversation_key,
            "turnKey": turn_key,
            "model": (
                alias(context.models, row["model"], "model") if row["model"] else None
            ),
            "effort": row["effort"],
            "mode": row["collaboration_mode"],
            "tier": row["service_tier"],
            "contextWindowTokens": row["context_window_tokens"],
        }
    if table_name == "compaction_events":
        return {
            "conversationKey": conversation_key,
            "turnKey": turn_key,
            "timestamp": timestamp(row["timestamp"]),
        }
    if table_name == "subagents":
        common = (str(row["provider"]), str(row["source_machine"]))
        return {
            "conversationKey": context.external_keys.get(
                (*common, str(row["parent_thread_id"]))
            ),
            "childConversationKey": context.external_keys.get(
                (*common, str(row["child_thread_id"]))
            ),
            "provider": row["provider"],
            "machine": alias(context.machines, row["source_machine"], "machine"),
            "status": row["status"],
            "createdAtMs": epoch(row["created_at_ms"]),
            "updatedAtMs": epoch(row["updated_at_ms"]),
            "role": alias(
                context.roles,
                row["agent_role"] or "unspecified",
                "role",
            ),
            "tokens": row["tokens_used"],
        }
    if table_name == "ingestion_runs":
        return {
            "provider": row["provider"],
            "ingestedAt": timestamp(row["ingested_at"]),
            "received": row["conversations_received"],
            "written": row["conversations_written"],
            "skipped": row["conversations_skipped"],
            "malformed": row["malformed_records"],
            "duplicates": row["duplicate_conversations"],
        }
    raise ValueError("unknown_dashboard_table")


def _round_timestamp(value: Any) -> Any:
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return f"{instant.date().isoformat()}T00:00:00+00:00"


def _round_epoch_day(value: Any) -> Any:
    if (
        not isinstance(value, int | float)
        or isinstance(value, bool)
        or not math.isfinite(value)
    ):
        return None
    try:
        instant = datetime.fromtimestamp(value / 1000, UTC)
    except (OSError, OverflowError, ValueError):
        return None
    rounded = instant.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(rounded.timestamp() * 1000)


def _tool_category(name: str) -> str:
    if name in {
        "spawn_agent",
        "wait_agent",
        "list_agents",
        "send_message",
        "followup_task",
        "interrupt_agent",
    }:
        return "Agent coordination"
    if name in {"exec_command", "write_stdin", "wait"}:
        return "Shell and processes"
    if name in {"apply_patch", "view_image"}:
        return "Files and workspace"
    if name == "web__run":
        return "Web"
    if name in {"update_plan", "create_goal", "get_goal", "update_goal"}:
        return "Planning"
    if "imagegen" in name:
        return "Media"
    if name.startswith("mcp__") or "mcp_resource" in name:
        return "Integrations"
    return "Other"
