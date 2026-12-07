"""Usage insight indicators shared by ``report insights`` and the dashboard widget.

Every indicator is a correlation or an estimate derived from approved, content-free
usage metadata: token counters, turn and work-item statuses, compaction events,
context samples, tool names, and subagent relationships. None of them measures
quality, productivity, or billing. The definitions and thresholds below are
documented in ``docs/usage.md`` and mirrored by ``usageInsights`` in
``packages/analytics``; a cross-check fixture keeps both implementations equal.

``report insights`` uses SQL aggregates over the dashboard selection without
materializing the dataset. Indicator coverage uses declared adapter capabilities,
with whole-store evidence for context samples and turn-attached tool calls. The
routing simulation reprices stored calls at read time and is an estimate at public
API list prices, never an invoice or a guaranteed saving.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import Connection, Engine

from cli_consumption.dashboard import (
    _dashboard_snapshot,
    share_safe_labels,
)
from cli_consumption.pricing import (
    PriceTable,
    bundled_pricing,
    estimate_stored_call,
    stored_call_tokens,
)
from cli_consumption.reporting import (
    ExportWindow,
    ReportFilters,
    iter_report_rows,
    report_statement,
)
from cli_consumption.storage import initialize_database
from cli_consumption.timestamps import canonical_timestamp
from cli_consumption.usage_report import UNTIMED_SEMANTICS, UsageQueryError

INSIGHTS_SCHEMA = "cli-consumption/usage-insights"
INSIGHTS_SCHEMA_VERSION = 1
INSIGHTS_NOTICE = (
    "Correlations derived from usage metadata only; not a measure of quality, "
    "productivity, or billing."
)
ROUTING_NOTICE = (
    "What-if estimate at public API list prices with unchanged token counts; "
    "not an invoice, a recommendation, or a guaranteed saving."
)
LOW_CACHE_MIN_INPUT_TOKENS = 100_000
LOW_CACHE_RATE = Decimal("0.5")
FREQUENT_COMPACTIONS = 3
REPEATED_TOOL_RUN = 3
TREND_WEEKS = 8
MAX_INSIGHT_ROWS = 10
RATIO_DIGITS = 6
COST_QUANTUM = Decimal("0.000001")
_SIGNAL_KEYS = {
    "cache": "cache",
    "compaction": "compaction",
    "aborts": "aborts",
    "work_items": "workItems",
    "delegation": "delegation",
    "pressure": "pressure",
    "tool_runs": "toolRuns",
}
_MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,254}$")


@dataclass(frozen=True, slots=True)
class RoutingQuery:
    """Reprice ``share`` of the calls of one model as if another model served them."""

    source_model: str
    target_model: str
    share: Decimal = Decimal(1)

    def __post_init__(self) -> None:
        for model in (self.source_model, self.target_model):
            if not _MODEL_NAME.fullmatch(model):
                raise UsageQueryError("invalid_route_model")
        if not Decimal(0) < self.share <= Decimal(1):
            raise UsageQueryError("invalid_route_share")


@dataclass(frozen=True, slots=True)
class InsightsQuery:
    window: ExportWindow = field(default_factory=ExportWindow)
    filters: ReportFilters = field(default_factory=ReportFilters)
    share_safe: bool = False
    # None selects the price table bundled with this release.
    pricing: PriceTable | None = None
    routing: RoutingQuery | None = None


@dataclass(frozen=True, slots=True)
class InsightsReport:
    window: ExportWindow
    filters: dict[str, tuple[str, ...]]
    share_safe: bool
    indicators: dict[str, Any]
    routing: dict[str, Any] | None
    pricing: PriceTable

    def to_dict(self) -> dict[str, Any]:
        """Return the deterministic, versioned insights contract."""
        return {
            "schema": INSIGHTS_SCHEMA,
            "schema_version": INSIGHTS_SCHEMA_VERSION,
            "window": self.window.metadata(day_precision=self.share_safe),
            "filters": {key: list(values) for key, values in self.filters.items()},
            "share_safe": self.share_safe,
            "notice": INSIGHTS_NOTICE,
            "pricing": self.pricing.metadata(),
            "indicators": _rounded(self.indicators),
            "routing": self.routing,
        }


def aggregate_insights(engine: Engine, query: InsightsQuery) -> InsightsReport:
    """Compute every indicator from one coherent database snapshot.

    SQL aggregates match the dashboard's indicators for the same window and filters.
    Memory follows the number of selected conversations rather than records, so the
    dashboard's record and selected-value limits do not apply. The identifier and
    label index keeps the dashboard's 128 MiB budget.
    """
    from cli_consumption.insights_sql import sql_insights
    from cli_consumption.tool_outcomes import tool_outcome_report

    prices = query.pricing or bundled_pricing()
    initialize_database(engine)
    with _dashboard_snapshot(engine) as connection:
        models: dict[str, str] = {}
        projects: dict[str, str] = {}
        machines: dict[str, str] = {}
        if query.share_safe:
            labels = share_safe_labels(
                connection, window=query.window, filters=query.filters
            )
            models, projects, machines = labels.models, labels.projects, labels.machines
        routing = (
            None
            if query.routing is None
            else simulate_routing(
                connection,
                query.window,
                query.filters,
                prices,
                query.routing,
                share_safe=query.share_safe,
                model_labels=models if query.share_safe else None,
            )
        )
        indicators = sql_insights(
            connection,
            window=query.window,
            filters=query.filters,
            share_safe=query.share_safe,
            models=models,
            projects=projects,
        )
        if not query.share_safe:
            indicators["tool_outcomes"] = tool_outcome_report(
                connection, query.window, query.filters
            )

    def label(mapping: dict[str, str], value: str, prefix: str) -> str:
        return mapping.get(value, f"{prefix}-unmapped") if query.share_safe else value

    filters = query.filters
    return InsightsReport(
        window=query.window,
        filters={
            "providers": filters.providers,
            "projects": tuple(label(projects, v, "project") for v in filters.projects),
            "machines": tuple(label(machines, v, "machine") for v in filters.machines),
            "models": tuple(label(models, v, "model") for v in filters.models),
        },
        share_safe=query.share_safe,
        indicators=indicators,
        routing=routing,
        pricing=prices,
    )


def simulate_routing(
    connection: Connection,
    window: ExportWindow,
    filters: ReportFilters,
    prices: PriceTable,
    query: RoutingQuery,
    *,
    share_safe: bool = False,
    model_labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Reprice a share of one model's calls at another model's list prices.

    Calls are selected like the report totals, using the call timestamp when known
    and the start of its turn otherwise.
    Only additive calls priced under both models enter the sums; every other call
    of the source model is counted as unpriced. Token counts are assumed unchanged,
    which a different model would not guarantee.
    """
    from cli_consumption.adapters.registry import ADAPTER_SPECS

    semantics = {spec.name: spec.token_semantics for spec in ADAPTER_SPECS}
    providers = {
        str(row["id"]): str(row["provider"])
        for row in iter_report_rows(
            connection, "conversations", window, filters=filters
        )
    }
    if share_safe:
        # Share-safe selections run on UTC days, like the share-safe dashboard.
        bounds = window.metadata(day_precision=True)
        since, until = bounds["since"], bounds["until"]
    else:
        since = None if window.since is None else canonical_timestamp(window.since)
        until = None if window.until is None else canonical_timestamp(window.until)

    def inside(value: str | None) -> bool:
        return (
            value is not None
            and (since is None or value >= since)
            and (until is None or value < until)
        )

    calls = priced = 0
    current = simulated = Decimal(0)
    # Each call carries the start of its turn when that turn is selected, so no
    # index of turns is held in memory.
    calls_sql = (
        report_statement(
            connection, "model_calls", window, filters=filters, include_unreported=True
        )
        .order_by(None)
        .subquery("routing_calls")
    )
    turns_sql = (
        report_statement(
            connection, "turns", window, filters=filters, deduplicate=False
        )
        .order_by(None)
        .subquery("routing_turns")
    )
    statement = (
        select(calls_sql, turns_sql.c.started_at.label("routing_turn_started_at"))
        .select_from(
            calls_sql.outerjoin(turns_sql, turns_sql.c.id == calls_sql.c.turn_id)
        )
        .where(calls_sql.c.model == query.source_model)
        # The order of the Decimal sums follows the former iteration by id.
        .order_by(calls_sql.c.id)
    )
    result = connection.execution_options(stream_results=True, yield_per=1_000).execute(
        statement
    )
    for mapping in result.mappings().yield_per(1_000):
        row = dict(mapping)
        turn_start = row.pop("routing_turn_started_at")
        conversation = str(row["conversation_id"])
        if conversation not in providers:
            continue
        kind = semantics.get(providers[conversation], "unavailable")
        if (
            window.bounded
            and kind not in UNTIMED_SEMANTICS
            and not inside(row["timestamp"] or turn_start)
        ):
            continue
        calls += 1
        cost = estimate_stored_call(prices, kind, row)
        alternative = (
            None
            if cost is None
            else prices.call_cost(query.target_model, stored_call_tokens(row))
        )
        if cost is None or alternative is None:
            continue
        priced += 1
        current += cost
        simulated += alternative
    difference = query.share * (simulated - current)

    def label(model: str) -> str:
        if model_labels is None:
            return model
        return model_labels.get(model, "model-unmapped")

    def amount(value: Decimal) -> float | None:
        if not priced:
            return None
        return float(value.quantize(COST_QUANTUM, ROUND_HALF_EVEN))

    return {
        "source_model": label(query.source_model),
        "target_model": label(query.target_model),
        "share": float(query.share),
        "calls": calls,
        "priced_calls": priced,
        "unpriced_calls": calls - priced,
        "current_cost": amount(current),
        "simulated_cost": amount(current + difference),
        "estimated_difference": amount(difference),
        "notice": ROUTING_NOTICE,
    }


@dataclass(slots=True)
class _CacheGroup:
    input_tokens: int = 0
    reads: int | None = None
    reported_input: int = 0
    uncovered: bool = False

    def add(self, input_tokens: int, reads: int | None) -> None:
        self.reported_input += input_tokens
        if reads is None:
            self.uncovered = True
        else:
            self.input_tokens += input_tokens
            self.reads = (self.reads or 0) + reads

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "cache_read_tokens": self.reads or 0,
            "rate": _share(self.reads or 0, self.input_tokens),
            "coverage": _share(self.input_tokens, self.reported_input),
            "partial": self.input_tokens > 0 and self.uncovered,
        }


def _cache_rows_from_groups(
    groups: dict[str, _CacheGroup], remainder: str
) -> list[dict[str, Any]]:
    """Order measured groups and fold the tail with its coverage."""
    ordered = sorted(
        ((name, group) for name, group in groups.items() if group.reads is not None),
        key=lambda item: (-item[1].input_tokens, _code_units(item[0])),
    )
    limit = (
        MAX_INSIGHT_ROWS if len(ordered) <= MAX_INSIGHT_ROWS else MAX_INSIGHT_ROWS - 1
    )
    rows = [
        {"label": name, "kind": "label", **group.to_dict()}
        for name, group in ordered[:limit]
    ]
    if len(ordered) <= MAX_INSIGHT_ROWS:
        return rows
    rest = [group for _, group in ordered[len(rows) :]]
    combined = _CacheGroup(
        input_tokens=sum(group.input_tokens for group in rest),
        reads=sum(group.reads or 0 for group in rest),
        reported_input=sum(group.reported_input for group in rest),
        uncovered=any(group.uncovered for group in rest),
    )
    return [*rows, {"label": remainder, "kind": "remainder", **combined.to_dict()}]


def _share(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator > 0 else None


def _code_units(value: str) -> bytes:
    """Order strings by UTF-16 code units, like the dashboard calculations."""
    return value.encode("utf-16-be", "surrogatepass")


def _rounded(value: Any) -> Any:
    if isinstance(value, float):
        return round(value, RATIO_DIGITS)
    if isinstance(value, dict):
        return {key: _rounded(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_rounded(item) for item in value]
    return value


def render_insights(report: InsightsReport, *, width: int, color: bool = False) -> str:
    """Render the insights as plain text; ``n/a`` is never a zero value."""
    from cli_consumption.terminal_report import NOT_AVAILABLE, safe_label

    data = report.indicators
    lines: list[str] = []

    def heading(text: str) -> None:
        if lines:
            lines.append("")
        lines.append(f"\x1b[1m{text}\x1b[0m" if color else text)

    def item(label: str, value: str) -> None:
        lines.append(f"  {label:<26} {value}")

    def measured(section: dict[str, Any], label: str, value: str) -> None:
        # Counts without any covered provider are unknown, not zero.
        item(label, value if section["providers"] else NOT_AVAILABLE)

    def unavailable(section: dict[str, Any], reason: str) -> None:
        missing = section["unavailable_providers"]
        if missing:
            labels = ", ".join(safe_label(name) for name in missing)
            lines.extend(_wrapped(f"n/a for {labels}: {reason}", width, indent="  "))

    window = report.window.metadata(day_precision=report.share_safe)
    lines.append(
        "Usage insights"
        + (
            ""
            if window["since"] is None and window["until"] is None
            else f" ({window['since'] or 'start'} to {window['until'] or 'now'})"
        )
    )
    lines.extend(_wrapped(INSIGHTS_NOTICE, width))

    if "tool_outcomes" in data:
        outcomes = data["tool_outcomes"]
        heading("Tool outcomes")
        lines.extend(_wrapped(outcomes["label"], width))
        item(
            "Terminal failure rate",
            f"{_percent(outcomes['rate'])} ({_count(outcomes['failed'])} of "
            f"{_count(outcomes['known'])} known outcomes)",
        )
        item("Unknown outcomes", _count(outcomes["unknown"]))
        for row in outcomes["coverage"]:
            item(
                row["source"],
                f"{_count(row['completed'])} completed, "
                f"{_count(row['failed'])} failed, "
                f"{_count(row['unknown'])} unknown",
            )

    cache = data["cache"]
    heading("Cache efficiency")
    cache_rate = _cache_rate_label(cache)
    if cache["rate"] is not None:
        cache_rate += (
            f" ({_count(cache['cache_read_tokens'])} of "
            f"{_count(cache['input_tokens'])} input tokens)"
        )
    item("Cache read rate", cache_rate)
    measured(
        cache,
        "Low-cache sessions",
        f"{cache['low_cache_sessions']} of {cache['eligible_sessions']} sessions with "
        f">= {LOW_CACHE_MIN_INPUT_TOKENS:,} input tokens "
        f"(< {int(LOW_CACHE_RATE * 100)}% cache reads)",
    )
    for title, rows in (
        ("By model", cache["by_model"]),
        ("By project", cache["by_project"]),
    ):
        if not rows:
            continue
        lines.append(f"  {title}:")
        for row in rows:
            label = safe_label(row["label"])
            if len(label) > 24:
                label = label[:23] + "~"
            lines.append(
                f"    {label:<24} {_cache_rate_label(row):>7}  "
                f"{_count(row['cache_read_tokens'])} / {_count(row['input_tokens'])}"
            )
    unavailable(cache, "the adapter does not report cache reads.")

    compaction = data["compaction"]
    pressure = data["pressure"]
    heading("Compactions and context pressure")
    measured(
        compaction,
        "Compactions",
        f"{compaction['events']} "
        f"({_number(compaction['per_100_turns'])} per 100 turns)",
    )
    measured(
        compaction,
        "Compacted sessions",
        f"{compaction['compacted_sessions']}, of which "
        f"{compaction['frequent_sessions']} with >= {FREQUENT_COMPACTIONS} compactions",
    )
    if compaction["trend"]:
        lines.append("  Weekly trend (UTC weeks, Monday start):")
        for week in compaction["trend"]:
            lines.append(
                f"    {week['week']}  {week['events']:>5} compactions  "
                f"{week['turns']:>6} turns  {_number(week['per_100_turns']):>7} / 100"
            )
    unavailable(compaction, "the adapter does not report compaction events.")
    measured(
        pressure,
        "High context pressure",
        f"{pressure['high_pressure_sessions']} of {pressure['sampled_sessions']} "
        "sampled sessions reached >= 80% of the window "
        f"({_percent(pressure['share'])})",
    )
    unavailable(pressure, "no context samples recorded.")

    aborts = data["aborts"]
    work = data["work_items"]
    repeats = data["tool_repeats"]
    heading("Interruptions and failures (technical status, not task quality)")
    measured(
        aborts,
        "Aborted turns",
        f"{aborts['aborted_turns']} of {aborts['closed_turns']} closed turns "
        f"({_percent(aborts['rate'])})",
    )
    unavailable(aborts, "the adapter does not report aborted turns.")
    measured(
        work,
        "Failed work items",
        f"{work['failed']} of {work['finished']} finished items "
        f"({_percent(work['rate'])})",
    )
    unavailable(work, "the adapter does not report failed work items.")
    if repeats["available"]:
        measured(
            repeats,
            "Repeated tool runs",
            f"{repeats['turns_with_runs']} of {repeats['tool_turns']} turns with tools "
            f"({_percent(repeats['share'])}); {repeats['runs']} runs of >= "
            f"{REPEATED_TOOL_RUN} identical consecutive tool calls",
        )
        unavailable(repeats, "no tool calls attached to turns recorded.")
    else:
        item("Repeated tool runs", "n/a in share-safe output (tool names are hidden)")

    delegation = data["delegation"]
    heading("Delegation")
    measured(
        delegation,
        "Subagent token share",
        f"{_percent(delegation['share'])} ({_count(delegation['delegated_tokens'])} of "
        f"{_count(delegation['total_tokens'])} tokens, "
        f"{delegation['delegated_sessions']} subagent sessions)",
    )
    unavailable(delegation, "the adapter does not report subagent relationships.")

    routing = report.routing
    if routing is not None:
        currency = report.pricing.currency
        heading("Routing what-if")
        item(
            "Scenario",
            f"{_percent(routing['share'])} of {safe_label(routing['source_model'])} "
            f"calls priced as {safe_label(routing['target_model'])}",
        )
        item(
            "Priced calls",
            f"{routing['priced_calls']} of {routing['calls']} "
            f"({routing['unpriced_calls']} unpriced, left out)",
        )
        item("Current estimate", _money(routing["current_cost"], currency))
        item("Simulated estimate", _money(routing["simulated_cost"], currency))
        item(
            "Estimated difference",
            _money(routing["estimated_difference"], currency, signed=True),
        )
        lines.extend(_wrapped(ROUTING_NOTICE, width))

    lines.append("")
    override = report.pricing.override_version
    lines.extend(
        _wrapped(
            f"Pricing {report.pricing.version}"
            + ("" if override is None else f" with override {override}")
            + ". n/a: the indicator is unavailable for this selection; it is never "
            "a zero value. Definitions: docs/usage.md#usage-insights.",
            width,
        )
    )
    return "\n".join(lines) + "\n"


def _wrapped(text: str, width: int, indent: str = "") -> list[str]:
    import textwrap

    return textwrap.wrap(
        text,
        width=max(20, width),
        initial_indent=indent,
        subsequent_indent=indent,
    )


def _cache_rate_label(cache: dict[str, Any]) -> str:
    rate = _percent(cache["rate"])
    if cache["partial"]:
        rate += f" (partial, {_percent(cache['coverage'])} covered)"
    elif cache["coverage"] == 0:
        rate += f" ({_percent(cache['coverage'])} covered)"
    return rate


def _percent(value: float | None) -> str:
    return "n/a" if value is None else f"{100 * value:.1f}%"


def _number(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f}"


def _count(value: int) -> str:
    return f"{value:,}"


def _money(value: float | None, currency: str, *, signed: bool = False) -> str:
    if value is None:
        return "n/a"
    amount = Decimal(str(value)).quantize(Decimal("0.01"), ROUND_HALF_EVEN)
    sign = "+" if signed and amount > 0 else ""
    return f"{sign}{amount:,.2f} {currency}"
