"""Evaluate calendar budgets and collector quotas from normalized observations."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from decimal import Decimal
from enum import IntEnum, StrEnum
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Any

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.engine import Connection, Engine, RowMapping

from cli_consumption.adapters._shared import (
    ProviderDataLimitError,
    ProviderFileTypeError,
    read_bounded_bytes,
)
from cli_consumption.adapters.registry import ADAPTER_SPECS
from cli_consumption.models import MAX_RATE_LIMIT_WINDOW_MINUTES
from cli_consumption.pricing import (
    COST_NOTICE,
    PriceTable,
    bundled_pricing,
    estimate_stored_call,
)
from cli_consumption.reporting import (
    COUNTER_TOKEN_COLUMNS,
    ReportFilters,
    replicated_calls,
    report_snapshot,
)
from cli_consumption.schema import verify_current_database_schema
from cli_consumption.statusline_quota import WINDOW_MINUTES
from cli_consumption.storage import (
    Conversation,
    ModelCall,
    RateLimitSample,
    StatuslineQuotaObservation,
)
from cli_consumption.timestamps import canonical_timestamp
from cli_consumption.usage_report import (
    ADDITIVE,
    UsageQueryError,
    _read_snapshot,
    report_filters,
    resolve_timezone,
)

MAX_CONFIG_BYTES = 64 * 1024
MAX_RULES = 32
MAX_LIMIT = 10**12
USD_AMOUNT = re.compile(r"[0-9]{1,13}(?:\.[0-9]{1,6})?")
PROVIDER_SEMANTICS = {spec.name: spec.token_semantics for spec in ADAPTER_SPECS}
ADDITIVE_PROVIDERS = tuple(
    name for name, semantics in PROVIDER_SEMANTICS.items() if semantics == ADDITIVE
)
NOTICE = f"Budgets use collected local usage. {COST_NOTICE}"


class Metric(StrEnum):
    TOKENS = "tokens"
    ESTIMATED_COST_USD = "estimated_cost_usd"


class Period(StrEnum):
    DAY = "day"
    WEEK = "week"
    MONTH = "month"

    def dates(self, day: date) -> tuple[date, date]:
        if self is Period.WEEK:
            start = day - timedelta(days=day.weekday())
            return start, start + timedelta(days=7)
        if self is Period.MONTH:
            start = day.replace(day=1)
            return start, (start + timedelta(days=32)).replace(day=1)
        return day, day + timedelta(days=1)


class Status(IntEnum):
    OK = 0
    UNAVAILABLE = 1
    WARNING = 10
    EXCEEDED = 11

    @property
    def exit_code(self) -> int:
        return 0 if self is Status.UNAVAILABLE else self.value


@dataclass(frozen=True, slots=True)
class BudgetRule:
    metric: Metric
    period: Period
    warning: int | Decimal
    limit: int | Decimal
    filters: ReportFilters


@dataclass(frozen=True, slots=True)
class QuotaRule:
    provider: str
    window: str
    window_minutes: int
    max_age: timedelta
    warning: float
    limit: float
    source_machine: str | None = None


@dataclass(frozen=True, slots=True)
class _QuotaObservation:
    observed_at: datetime
    window_minutes: int
    used_percent: float


@dataclass(frozen=True, slots=True)
class BudgetConfig:
    zone: tzinfo
    rules: tuple[BudgetRule, ...]
    quota_rules: tuple[QuotaRule, ...] = ()


def load_budgets(path: Path, *, collector: bool = False) -> BudgetConfig:
    """Load a bounded, strict UTF-8 JSON file without disclosing its contents."""
    try:
        data = read_bounded_bytes(path.expanduser(), maximum=MAX_CONFIG_BYTES)
    except ProviderFileTypeError:
        raise UsageQueryError("budget_file_unreadable") from None
    except ProviderDataLimitError as error:
        code = (
            "budget_file_too_large"
            if str(error) == "provider_file_too_large"
            else "budget_file_unreadable"
        )
        raise UsageQueryError(code) from None
    except (OSError, RuntimeError, ValueError):
        raise UsageQueryError("budget_file_unreadable") from None
    try:
        document = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
        keys = {"version", "timezone", "budgets"}
        if collector:
            keys.add("quota")
        if not isinstance(document, dict) or set(document) - keys:
            raise ValueError
        version, rules = document["version"], document.get("budgets", [])
        timezone = document.get("timezone", "UTC")
        quota_rules = _quota_rules(document["quota"]) if "quota" in document else ()
        if (
            type(version) is not int
            or version != 1
            or not isinstance(timezone, str)
            or not isinstance(rules, list)
            or len(rules) > MAX_RULES
            or not (rules or quota_rules)
        ):
            raise ValueError
        return BudgetConfig(
            resolve_timezone(timezone),
            tuple(_rule(rule) for rule in rules),
            quota_rules,
        )
    except (KeyError, ValueError, RecursionError):
        raise UsageQueryError("budget_file_invalid") from None


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _selector(rule: dict[str, Any], key: str, maximum: int) -> tuple[str, ...]:
    if key not in rule:
        return ()
    value = rule[key]
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= maximum
        or any(unicodedata.category(character) in {"Cc", "Cs"} for character in value)
    ):
        raise ValueError
    return (value,)


def _threshold(value: object, metric: Metric) -> int | Decimal:
    if metric is Metric.TOKENS and type(value) is int:
        return value
    if (
        metric is Metric.ESTIMATED_COST_USD
        and isinstance(value, str)
        and USD_AMOUNT.fullmatch(value)
    ):
        return Decimal(value)
    raise ValueError


def _rule(value: object) -> BudgetRule:
    if not isinstance(value, dict) or set(value) - {
        "metric",
        "period",
        "warning",
        "limit",
        "provider",
        "project",
        "model",
    }:
        raise ValueError
    metric = Metric(value["metric"])
    period = Period(value["period"])
    warning = _threshold(value["warning"], metric)
    limit = _threshold(value["limit"], metric)
    if not 0 < warning < limit <= MAX_LIMIT:
        raise ValueError
    filters = report_filters(
        providers=_selector(value, "provider", 64),
        projects=_selector(value, "project", 512),
        models=_selector(value, "model", 255),
    )
    return BudgetRule(metric, period, warning, limit, filters)


def _quota_rules(value: object) -> tuple[QuotaRule, ...]:
    if not isinstance(value, dict) or set(value) != {"version", "rules"}:
        raise ValueError
    version, rules = value["version"], value["rules"]
    if (
        type(version) is not int
        or version != 1
        or not isinstance(rules, list)
        or not 1 <= len(rules) <= MAX_RULES
    ):
        raise ValueError
    return tuple(_quota_rule(rule) for rule in rules)


def _quota_rule(value: object) -> QuotaRule:
    if not isinstance(value, dict):
        raise ValueError
    provider, window = value["provider"], value["window"]
    keys = {"provider", "window", "max_age_seconds", "warning", "limit"}
    source_machine = None
    if provider == "codex" and window in ("primary", "secondary"):
        keys.update(("source_machine", "window_minutes"))
        source_machine = value["source_machine"]
        # Match the stored source label rather than a report filter.
        if (
            not isinstance(source_machine, str)
            or not 1 <= len(source_machine) <= 255
            or any(
                ord(character) < 32 or unicodedata.category(character) == "Cs"
                for character in source_machine
            )
        ):
            raise ValueError
        minutes = value["window_minutes"]
        if (
            type(minutes) is not int
            or not 1 <= minutes <= MAX_RATE_LIMIT_WINDOW_MINUTES
        ):
            raise ValueError
    elif provider == "claude" and window in ("5h", "7d"):
        minutes = WINDOW_MINUTES[window]
        if minutes is None:
            raise ValueError
    else:
        raise ValueError
    if set(value) != keys:
        raise ValueError
    age, warning, limit = value["max_age_seconds"], value["warning"], value["limit"]
    if (
        type(age) is not int
        or not 1 <= age <= minutes * 60
        or type(warning) not in (int, float)
        or type(limit) not in (int, float)
        or not 0 < warning < limit <= 100
    ):
        raise ValueError
    return QuotaRule(
        provider,
        window,
        minutes,
        timedelta(seconds=age),
        warning,
        limit,
        source_machine,
    )


def _latest_quota_observation(
    connection: Connection,
    rule: QuotaRule,
    now: datetime,
    deadline: float,
    *,
    window_minutes: int,
) -> _QuotaObservation | None:
    if rule.provider == "codex":
        sample = RateLimitSample.__table__
        conversation = Conversation.__table__
        observed = sample.c.timestamp
        since = canonical_timestamp(now - timedelta(minutes=window_minutes))
        statement = (
            select(
                observed.label("observed_at"),
                sample.c.resets_at,
                sample.c.used_percent,
                sample.c.window_minutes,
            )
            .join(conversation, conversation.c.id == sample.c.conversation_id)
            .where(
                conversation.c.provider == rule.provider,
                conversation.c.source_machine == rule.source_machine,
                observed >= since,
            )
        )
    elif rule.provider == "claude" and connection.dialect.name == "sqlite":
        # Only the local SQLite statusline can populate this table.
        sample = StatuslineQuotaObservation.__table__
        statement = select(
            sample.c.observed_at, sample.c.resets_at, sample.c.used_percent
        )
    else:
        return None

    # Ingested timestamps are canonical UTC. Still check ordering and validate
    # the timestamps returned by SQL under the shared deadline.
    until = canonical_timestamp(now)
    latest = None
    latest_instant = ""
    conflicting = False
    with _budget_rows(
        connection, statement.where(sample.c.window == rule.window), deadline
    ) as rows:
        for row in rows:
            timestamp = row["observed_at"]
            if not isinstance(timestamp, str):
                return None
            try:
                instant = canonical_timestamp(timestamp)
            except ValueError:
                # Its order cannot be established.
                return None
            if instant > until:
                continue
            if instant > latest_instant:
                latest, latest_instant, conflicting = row, instant, False
            elif instant == latest_instant and row != latest:
                conflicting = True
    if latest is None or conflicting or latest["observed_at"] != latest_instant:
        return None

    reset, percent = latest["resets_at"], latest["used_percent"]
    minutes = latest.get("window_minutes", rule.window_minutes)
    if (
        type(minutes) is not int
        or not 1 <= minutes <= MAX_RATE_LIMIT_WINDOW_MINUTES
        or type(percent) not in (int, float)
        or not 0 <= percent <= 100
        or not isinstance(reset, str)
    ):
        return None
    try:
        if canonical_timestamp(reset) != reset:
            return None
        resets_at = datetime.fromisoformat(reset)
    except ValueError:
        return None
    observed_at = datetime.fromisoformat(latest_instant)
    if not now < resets_at or resets_at - observed_at > timedelta(minutes=minutes):
        return None
    return _QuotaObservation(observed_at, minutes, percent)


def _evaluate_quotas(
    connection: Connection, rules: Sequence[QuotaRule], now: datetime, deadline: float
) -> Status | None:
    windows: dict[tuple[str, str | None, str], int] = {}
    for rule in rules:
        stream = (rule.provider, rule.source_machine, rule.window)
        windows[stream] = max(windows.get(stream, 0), rule.window_minutes)

    observations: dict[tuple[str, str | None, str], _QuotaObservation | None] = {}
    status = None
    for rule in rules:
        stream = (rule.provider, rule.source_machine, rule.window)
        # Rules on the same stream can have different durations, ages or thresholds.
        if stream not in observations:
            observations[stream] = _latest_quota_observation(
                connection, rule, now, deadline, window_minutes=windows[stream]
            )
        observation = observations[stream]
        value = None
        if (
            observation is not None
            and observation.window_minutes == rule.window_minutes
            and now - observation.observed_at <= rule.max_age
        ):
            value = observation.used_percent
        state = _status(rule, value)
        status = state if status is None else max(status, state)
    return status


def _measure(
    connection: Connection,
    rule: BudgetRule,
    start: datetime,
    as_of: datetime,
    prices: PriceTable,
    deadline: float | None = None,
) -> int | Decimal | None:
    call = ModelCall.__table__
    conversation = Conversation.__table__
    since, until = canonical_timestamp(start), canonical_timestamp(as_of)
    timed = and_(call.c.timestamp >= since, call.c.timestamp <= until)
    overlap = and_(
        or_(conversation.c.ended_at.is_(None), conversation.c.ended_at >= since),
        or_(conversation.c.started_at.is_(None), conversation.c.started_at <= until),
    )
    additive = conversation.c.provider.in_(ADDITIVE_PROVIDERS)
    # Untimed and non-additive observations may establish incompleteness when
    # their conversation overlaps the elapsed period. They cannot price a call.
    possible_usage = or_(
        and_(additive, timed),
        and_(
            overlap,
            or_(call.c.timestamp.is_(None), and_(~additive, call.c.timestamp <= until)),
        ),
    )
    replicas = replicated_calls(connection)
    cost_budget = rule.metric is Metric.ESTIMATED_COST_USD
    counters = COUNTER_TOKEN_COLUMNS if cost_budget else ("total_tokens",)
    columns = [
        conversation.c.provider,
        call.c.timestamp,
        *(call.c[name] for name in counters),
    ]
    if cost_budget:
        columns.extend([call.c.model, call.c.cache_write_1h_input_tokens])
    statement = (
        select(*columns)
        .select_from(
            call.join(conversation, conversation.c.id == call.c.conversation_id)
        )
        .where(possible_usage, call.c.id.not_in(select(replicas.c.id)))
    )
    for column, values in (
        (conversation.c.provider, rule.filters.providers),
        (conversation.c.project, rule.filters.projects),
        (call.c.model, rule.filters.models),
    ):
        if values:
            statement = statement.where(column.in_(values))

    total: int | Decimal | None = None
    complete = True
    with _budget_rows(connection, statement, deadline) as rows:
        for row in rows:
            if any(type(row[name]) is not int or row[name] < 0 for name in counters):
                raise ValueError("Invalid stored token counter")
            one_hour = row.get("cache_write_1h_input_tokens")
            if one_hour is not None and (type(one_hour) is not int or one_hour < 0):
                raise ValueError("Invalid stored cache-write counter")
            # Validate every matching row even after the total becomes unavailable.
            if not complete:
                continue
            semantics = PROVIDER_SEMANTICS.get(row["provider"])
            if (
                semantics != ADDITIVE
                or row["timestamp"] is None
                or row["total_tokens"] == 0
            ):
                complete = False
                continue
            value = (
                estimate_stored_call(prices, semantics, row)
                if cost_budget
                else row["total_tokens"]
            )
            if value is None:
                complete = False
            else:
                total = value if total is None else total + value
    return total if complete else None


def _apply_budget_deadline(connection: Connection, deadline: float) -> None:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("budget evaluation timed out")
    if connection.dialect.name == "postgresql":
        # PostgreSQL applies statement_timeout independently to each FETCH.
        connection.exec_driver_sql(
            f"SET LOCAL statement_timeout = {max(1, int(remaining * 1_000))}"
        )


@contextmanager
def _budget_rows(
    connection: Connection, statement: Select, deadline: float | None
) -> Iterator[Iterator[RowMapping]]:
    if deadline is None or connection.dialect.name != "postgresql":
        with connection.execute(statement.execution_options(yield_per=1000)) as result:
            mappings = result.mappings()
            yield (
                iter(mappings)
                if deadline is None
                else _fetch_budget_rows(
                    connection, deadline, partial(mappings.fetchmany, 1000)
                )
            )
        return

    # Keep DECLARE and the first FETCH separate. SQLAlchemy's streaming result
    # fetches the first row during execute, before we could renew the timeout.
    compiled = statement.compile(
        dialect=connection.dialect, compile_kwargs={"render_postcompile": True}
    )
    _apply_budget_deadline(connection, deadline)
    connection.exec_driver_sql(
        f"DECLARE budget_summary_rows NO SCROLL CURSOR FOR {compiled}", compiled.params
    )
    yield _fetch_budget_rows(
        connection, deadline, partial(_fetch_postgresql, connection)
    )
    connection.exec_driver_sql("CLOSE budget_summary_rows")


def _fetch_postgresql(connection: Connection) -> Sequence[RowMapping]:
    with connection.exec_driver_sql(
        "FETCH FORWARD 1000 FROM budget_summary_rows"
    ) as result:
        return result.mappings().all()


def _fetch_budget_rows(
    connection: Connection,
    deadline: float,
    fetch: Callable[[], Sequence[RowMapping]],
) -> Iterator[RowMapping]:
    while True:
        _apply_budget_deadline(connection, deadline)
        rows = fetch()
        if not rows:
            return
        yield from rows


def _status(
    rule: BudgetRule | QuotaRule, value: int | float | Decimal | None
) -> Status:
    if value is None:
        return Status.UNAVAILABLE
    if value >= rule.limit:
        return Status.EXCEEDED
    if value >= rule.warning:
        return Status.WARNING
    return Status.OK


def _json_amount(value: int | Decimal | None) -> int | str | None:
    return format(value, "f") if isinstance(value, Decimal) else value


def check_budgets(
    engine: Engine,
    config: BudgetConfig,
    *,
    share_safe: bool = False,
    as_of: datetime | None = None,
) -> tuple[Status, dict[str, Any]]:
    """Evaluate every rule at one instant and from one coherent SQL snapshot."""
    now = datetime.now(UTC) if as_of is None else as_of.astimezone(UTC)
    prices = bundled_pricing()
    with _read_snapshot(engine) as connection:
        verify_current_database_schema(connection)
        status, rows = _evaluate_budgets(
            connection, config, now, prices, detailed=not share_safe
        )
    report = {
        "schema": "cli-consumption/budget-check",
        "schema_version": 1,
        "share_safe": share_safe,
        "status": status.name.lower(),
        "notice": NOTICE,
    }
    if not share_safe:
        report["budgets"] = rows
        if any(rule.metric is Metric.ESTIMATED_COST_USD for rule in config.rules):
            report["pricing"] = {
                "currency": prices.currency,
                "version": prices.version,
            }
    return status, report


def collector_budget_status(
    engine: Engine, config: BudgetConfig, *, timeout_seconds: float
) -> tuple[Status | None, Status | None]:
    """Evaluate status on the running collector's initialized schema."""
    deadline = monotonic() + timeout_seconds
    now = datetime.now(UTC)
    with report_snapshot(engine, timeout_seconds=timeout_seconds) as connection:
        calendar = None
        if config.rules:
            calendar, _ = _evaluate_budgets(
                connection,
                config,
                now,
                bundled_pricing(),
                detailed=False,
                deadline=deadline,
            )
        quota = _evaluate_quotas(connection, config.quota_rules, now, deadline)
    return calendar, quota


def _evaluate_budgets(
    connection: Connection,
    config: BudgetConfig,
    now: datetime,
    prices: PriceTable,
    *,
    detailed: bool,
    deadline: float | None = None,
) -> tuple[Status, list[dict[str, Any]]]:
    day = now.astimezone(config.zone).date()
    status = Status.OK
    rows = []
    for number, rule in enumerate(config.rules, 1):
        if deadline is not None:
            _apply_budget_deadline(connection, deadline)
        start, end = rule.period.dates(day)
        since = datetime.combine(start, time.min, tzinfo=config.zone)
        value = _measure(connection, rule, since, now, prices, deadline)
        state = _status(rule, value)
        status = max(status, state)
        if detailed:
            rows.append(
                {
                    "rule": number,
                    "metric": rule.metric.value,
                    "period": rule.period.value,
                    "start_date": start.isoformat(),
                    "end_date_exclusive": end.isoformat(),
                    "value": _json_amount(value),
                    "warning": _json_amount(rule.warning),
                    "limit": _json_amount(rule.limit),
                    "status": state.name.lower(),
                }
            )
    return status, rows


def render_budgets(report: dict[str, Any]) -> str:
    status = report["status"]
    lines = [f"Budget check: {'n/d' if status == 'unavailable' else status}"]
    for row in report.get("budgets", ()):
        metric = (
            "estimated cost (USD)"
            if row["metric"] == Metric.ESTIMATED_COST_USD
            else "tokens"
        )
        value = "n/d" if row["value"] is None else row["value"]
        state = "n/d" if row["status"] == "unavailable" else row["status"]
        lines.append(
            f"{row['rule']}. {row['period']} {metric}: {value} "
            f"(warning {row['warning']}, limit {row['limit']}) [{state}]"
        )
    if "pricing" in report:
        lines.append(f"Pricing version: {report['pricing']['version']}")
    lines.append(report["notice"])
    return "\n".join(lines)
