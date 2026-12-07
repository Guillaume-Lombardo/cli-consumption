"""Usage insight indicators shared by ``report insights`` and the dashboard widget.

Every indicator is a correlation or an estimate derived from approved, content-free
usage metadata: token counters, turn and work-item statuses, compaction events,
context samples, tool names, and subagent relationships. None of them measures
quality, productivity, or billing. The definitions and thresholds below are
documented in ``docs/usage.md`` and mirrored by ``usageInsights`` in
``packages/analytics``; a cross-check fixture keeps both implementations equal.

``report insights`` computes the indicators with SQL aggregates
(``insights_sql``) over the dashboard's selection, deduplication, and share-safe
pseudonymization, without materializing the dataset. ``compute_insights`` derives
the same values from a complete dashboard dataset; it mirrors ``usageInsights`` and
is the reference that the SQL aggregates are tested against. Indicator coverage
uses declared adapter capabilities, with whole-store evidence for context samples
and turn-attached tool calls. The routing simulation reprices stored calls at read
time and is an estimate at public API list prices, never an invoice or a guaranteed
saving.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import Connection, Engine

from cli_consumption.adapters.registry import USAGE_SIGNALS
from cli_consumption.dashboard import (
    INSIGHT_MEASURED_SEMANTICS,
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
# High context pressure: input at or above 4/5 of the context window.
HIGH_PRESSURE = (4, 5)
REPEATED_TOOL_RUN = 3
TREND_WEEKS = 8
MAX_INSIGHT_ROWS = 10
RATIO_DIGITS = 6
COST_QUANTUM = Decimal("0.000001")
_MEASURED = INSIGHT_MEASURED_SEMANTICS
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

    Shared indicators equal ``compute_insights`` of the dashboard dataset for the
    same window and filters, but come from SQL aggregates, so memory follows the number
    of selected conversations rather than records and the dashboard's record and
    selected-value limits do not apply. The identifier and label index keeps the
    dashboard's 128 MiB budget.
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


def compute_insights(dataset: dict[str, Any]) -> dict[str, Any]:
    """Compute the indicators of a complete dashboard dataset.

    Records are selected exactly like the dashboard's complete ("all") range, and
    the result mirrors ``usageInsights`` in ``packages/analytics`` with snake_case
    keys. Ratios are unrounded fractions; ``None`` means unavailable. Signal
    coverage comes from ``usageSignalCapabilities`` and ``insightSignals``; older
    datasets without this metadata fall back to their own records.
    """
    conversations = {row["key"]: row for row in dataset["conversations"]}
    selected = _all_range_slice(dataset, conversations)

    def provider(key: int | None) -> str:
        conversation = None if key is None else conversations.get(key)
        return (conversation or {}).get("provider") or "unknown"

    def measured(key: int) -> bool:
        return (conversations.get(key) or {}).get("tokenSemantics") in _MEASURED

    meta = dataset.get("meta", {})
    stored = meta.get("insightSignals")
    if isinstance(stored, dict):
        signals = {name: set(stored.get(key, ())) for name, key in _SIGNAL_KEYS.items()}
    else:
        signals = {
            "cache": {
                provider(call["conversationKey"])
                for call in dataset["modelCalls"]
                if measured(call["conversationKey"]) and call["cached_input_tokens"] > 0
            },
            "compaction": {
                provider(item["conversationKey"]) for item in dataset["compactions"]
            },
            "aborts": {
                provider(turn["conversationKey"])
                for turn in dataset["turns"]
                if turn["status"] == "aborted"
            },
            "work_items": {
                provider(item["conversationKey"])
                for item in dataset["workItems"]
                if item["status"] == "failed"
            },
            "delegation": {subagent["provider"] for subagent in dataset["subagents"]},
            "pressure": {
                provider(sample["conversationKey"])
                for sample in dataset["contextSamples"]
            },
            "tool_runs": {
                provider(tool["conversationKey"])
                for tool in dataset["toolCalls"]
                if tool["turnKey"] is not None
            },
        }
    declared = meta.get("usageSignalCapabilities")
    if isinstance(declared, dict):
        for name, key in _SIGNAL_KEYS.items():
            if key in USAGE_SIGNALS:
                signals[name] = set(declared.get(key, ()))

    children = {
        subagent["childConversationKey"]
        for subagent in dataset["subagents"]
        if subagent["childConversationKey"] is not None
    }
    present = sorted(
        {conversation["provider"] for conversation in selected["conversations"]},
        key=_code_units,
    )

    def coverage(covered: set[str]) -> dict[str, list[str]]:
        return {
            "providers": [value for value in present if value in covered],
            "unavailable_providers": [
                value for value in present if value not in covered
            ],
        }

    cache = _CacheGroup()
    by_model: defaultdict[str, _CacheGroup] = defaultdict(_CacheGroup)
    by_project: defaultdict[str, _CacheGroup] = defaultdict(_CacheGroup)
    sessions: dict[int, list[int]] = {}
    for call in selected["modelCalls"]:
        key = call["conversationKey"]
        has_tokens = measured(key)
        input_tokens = call["input_tokens"] if has_tokens else 0
        covered = has_tokens and provider(key) in signals["cache"]
        reads = call["cached_input_tokens"] if covered else None
        cache.add(input_tokens, reads)
        model = call["model"] or "unknown"
        project = (conversations.get(key) or {}).get("project") or "unknown"
        by_model[model].add(input_tokens, reads)
        by_project[project].add(input_tokens, reads)
        if reads is not None:
            entry = sessions.setdefault(key, [0, 0])
            entry[0] += input_tokens
            entry[1] += reads
    eligible = [
        entry for entry in sessions.values() if entry[0] >= LOW_CACHE_MIN_INPUT_TOKENS
    ]

    compactions = [
        item
        for item in selected["compactions"]
        if provider(item["conversationKey"]) in signals["compaction"]
    ]
    compaction_turns = [
        turn
        for turn in selected["turns"]
        if provider(turn["conversationKey"]) in signals["compaction"]
    ]
    per_session: dict[int, int] = {}
    for item in compactions:
        key = item["conversationKey"]
        per_session[key] = per_session.get(key, 0) + 1
    weeks: dict[str, list[int]] = {}
    for item in compactions:
        week = _utc_week(item["timestamp"])
        if week is not None:
            weeks.setdefault(week, [0, 0])[0] += 1
    for turn in compaction_turns:
        week = _utc_week(turn["startedAt"])
        if week is not None:
            weeks.setdefault(week, [0, 0])[1] += 1
    trend = [
        {
            "week": week,
            "events": events,
            "turns": turns,
            "per_100_turns": 100 * events / turns if turns else None,
        }
        for week, (events, turns) in sorted(weeks.items())[-TREND_WEEKS:]
    ]

    peaks: dict[int, bool] = {}
    numerator, denominator = HIGH_PRESSURE
    for sample in selected["contextSamples"]:
        high = (
            denominator * sample["inputTokens"]
            >= numerator * sample["contextWindowTokens"]
        )
        key = sample["conversationKey"]
        peaks[key] = peaks.get(key, False) or high
    high_sessions = sum(peaks.values())

    closed = [
        turn
        for turn in selected["turns"]
        if provider(turn["conversationKey"]) in signals["aborts"]
        and turn["status"] in {"completed", "aborted"}
    ]
    aborted = sum(turn["status"] == "aborted" for turn in closed)
    finished = [
        item
        for item in selected["workItems"]
        if provider(item["conversationKey"]) in signals["work_items"]
        and item["status"] in {"completed", "failed"}
    ]
    failed = sum(item["status"] == "failed" for item in finished)

    delegation_calls = [
        call
        for call in selected["modelCalls"]
        if measured(call["conversationKey"])
        and provider(call["conversationKey"]) in signals["delegation"]
    ]
    delegated_calls = [
        call for call in delegation_calls if call["conversationKey"] in children
    ]
    total_tokens = sum(call["total_tokens"] for call in delegation_calls)
    delegated_tokens = sum(call["total_tokens"] for call in delegated_calls)

    return {
        "cache": {
            **coverage(signals["cache"]),
            **cache.to_dict(),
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
            "events": len(compactions),
            "turns": len(compaction_turns),
            "per_100_turns": (
                100 * len(compactions) / len(compaction_turns)
                if compaction_turns
                else None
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
            "closed_turns": len(closed),
            "aborted_turns": aborted,
            "rate": _share(aborted, len(closed)),
        },
        "work_items": {
            **coverage(signals["work_items"]),
            "finished": len(finished),
            "failed": failed,
            "rate": _share(failed, len(finished)),
        },
        "tool_repeats": {
            **coverage(signals["tool_runs"]),
            **_tool_repeats(dataset, selected["toolCalls"]),
        },
        "delegation": {
            **coverage(signals["delegation"]),
            "total_tokens": total_tokens,
            "delegated_tokens": delegated_tokens,
            "share": _share(delegated_tokens, total_tokens),
            "delegated_sessions": len(
                {call["conversationKey"] for call in delegated_calls}
            ),
        },
    }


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


def _tool_repeats(
    dataset: dict[str, Any], tools: list[dict[str, Any]]
) -> dict[str, Any]:
    """Count runs of identical consecutive tool names inside each turn.

    Share-safe datasets carry tool categories instead of names, so runs would
    measure a different quantity; the indicator is unavailable there.
    """
    if dataset["meta"]["shareSafe"]:
        return {
            "available": False,
            "tool_turns": None,
            "turns_with_runs": None,
            "runs": None,
            "share": None,
        }
    by_turn: dict[int, list[dict[str, Any]]] = {}
    for tool in tools:
        if tool["turnKey"] is not None:
            by_turn.setdefault(tool["turnKey"], []).append(tool)
    runs = turns_with_runs = 0
    for tools in by_turn.values():
        turn_runs = length = 0
        previous: str | None = None
        for tool in sorted(tools, key=lambda item: item["sequence"]):
            name = tool["tool"]
            length = length + 1 if name is not None and name == previous else 1
            previous = name
            if name is not None and length == REPEATED_TOOL_RUN:
                turn_runs += 1
        runs += turn_runs
        turns_with_runs += bool(turn_runs)
    return {
        "available": True,
        "tool_turns": len(by_turn),
        "turns_with_runs": turns_with_runs,
        "runs": runs,
        "share": _share(turns_with_runs, len(by_turn)),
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


def _utc_week(value: Any) -> str | None:
    """Return the Monday (UTC) of a timestamp's ISO week, or None when undated."""
    if not isinstance(value, str) or not value:
        return None
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if instant.tzinfo is None:
        return None
    day = instant.astimezone(UTC).date()
    return (day - timedelta(days=day.weekday())).isoformat()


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


# Dashboard "all" range selection --------------------------------------------
#
# A faithful port of ``rangeFor("all")`` and ``selectSlice`` without interactive
# filters: the export window already applied the report filters, and the
# dashboard then keeps timestamped records inside its displayed UTC range.


def _epoch_ms(value: Any) -> int | None:
    """Return a timestamp's epoch milliseconds like ``Date.parse``, else None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if instant.tzinfo is None:
        return None
    return (instant - _EPOCH) // timedelta(milliseconds=1)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _numeric_epoch(value: Any) -> int | float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if value == value and abs(value) != float("inf") else None


def _all_range(dataset: dict[str, Any]) -> tuple[int | None, int, bool] | None:
    """Return (start, end, all_history) of the dashboard's "all" range."""
    timestamps: list[Any] = []
    for conversation in dataset["conversations"]:
        timestamps += [conversation["startedAt"], conversation["endedAt"]]
    for turn in dataset["turns"]:
        timestamps += [turn["startedAt"], turn["endedAt"]]
    for section in ("modelCalls", "toolCalls", "contextSamples", "compactions"):
        timestamps += [row["timestamp"] for row in dataset[section]]
    timestamps += [run["ingestedAt"] for run in dataset["ingestionRuns"]]
    dates: list[int | float] = [
        epoch for epoch in map(_epoch_ms, timestamps) if epoch is not None
    ]
    for value in [item["startedAtMs"] for item in dataset["workItems"]] + [
        subagent["createdAtMs"] for subagent in dataset["subagents"]
    ]:
        epoch = _numeric_epoch(value)
        if epoch is not None:
            dates.append(epoch)
    window = dataset["meta"].get("exportWindow") or {}
    export_start = _epoch_ms(window.get("since"))
    exclusive_end = _epoch_ms(window.get("until"))
    export_end = None if exclusive_end is None else exclusive_end - 1
    if dates:
        latest = max(dates)
    elif export_end is not None:
        latest = export_end
    elif export_start is not None:
        latest = export_start
    else:
        return None
    day_ms = 86_400_000
    maximum = int(latest // day_ms * day_ms + day_ms - 1)
    if export_end is not None and export_end < maximum:
        maximum = export_end
    if export_start is not None and maximum < export_start:
        maximum = export_start
    return export_start, maximum, export_start is None and export_end is None


def _all_range_slice(
    dataset: dict[str, Any], conversations: dict[int, dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    bounds = _all_range(dataset)
    start = None if bounds is None else bounds[0]
    # ``end`` is None exactly when the dataset has no range at all.
    end = None if bounds is None else bounds[1]
    all_history = bounds is None or bounds[2]

    def in_range(value: Any) -> bool:
        epoch = _epoch_ms(value)
        if end is None or epoch is None:
            return start is None
        return (start is None or epoch >= start) and epoch <= end

    def in_epoch_range(value: Any) -> bool:
        epoch = _numeric_epoch(value)
        if epoch is None:
            return start is None
        return (start is None or epoch >= start) and (end is None or epoch <= end)

    def conversation_in_range(conversation: dict[str, Any]) -> bool:
        if end is None:
            return True
        first = _epoch_ms(conversation["startedAt"])
        last = _epoch_ms(conversation["endedAt"])
        if first is None and last is None:
            return False
        return (start is None or last is None or last >= start) and (
            first is None or first <= end
        )

    def untimed(call: dict[str, Any]) -> bool:
        return (conversations.get(call["conversationKey"]) or {}).get(
            "tokenSemantics"
        ) in {"conversation-aggregate", "context-snapshot"}

    turn_starts = {turn["key"]: turn["startedAt"] for turn in dataset["turns"]}

    def call_in_range(call: dict[str, Any]) -> bool:
        if untimed(call):
            conversation = conversations.get(call["conversationKey"])
            return conversation is not None and conversation_in_range(conversation)
        timestamp = call["timestamp"] or turn_starts.get(call["turnKey"])
        return _epoch_ms(timestamp) is not None and in_range(timestamp)

    keys = set(conversations)
    calls = [
        call
        for call in dataset["modelCalls"]
        if call["conversationKey"] in keys and (all_history or call_in_range(call))
    ]
    turns = [
        turn
        for turn in dataset["turns"]
        if turn["conversationKey"] in keys and in_range(turn["startedAt"])
    ]
    tools = [
        tool
        for tool in dataset["toolCalls"]
        if tool["conversationKey"] in keys and in_range(tool["timestamp"])
    ]
    work = [
        item
        for item in dataset["workItems"]
        if item["conversationKey"] in keys and in_epoch_range(item["startedAtMs"])
    ]
    contexts = [
        sample
        for sample in dataset["contextSamples"]
        if sample["conversationKey"] in keys and in_range(sample["timestamp"])
    ]
    compactions = [
        item
        for item in dataset["compactions"]
        if item["conversationKey"] in keys and in_range(item["timestamp"])
    ]
    active = (
        {turn["conversationKey"] for turn in turns}
        | {call["conversationKey"] for call in calls}
        | {tool["conversationKey"] for tool in tools}
    )
    selected_conversations = [
        conversation
        for conversation in dataset["conversations"]
        if conversation_in_range(conversation) or conversation["key"] in active
    ]
    return {
        "conversations": selected_conversations,
        "turns": turns,
        "modelCalls": calls,
        "toolCalls": tools,
        "workItems": work,
        "contextSamples": contexts,
        "compactions": compactions,
    }


# Terminal rendering ---------------------------------------------------------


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
