"""Read active quota windows and local activity blocks from normalized data."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any, TypeVar

from sqlalchemy import select
from sqlalchemy.engine import Connection, Engine

from cli_consumption.adapters.registry import ADAPTER_SPECS
from cli_consumption.models import MAX_RATE_LIMIT_WINDOW_MINUTES
from cli_consumption.reporting import ReportFilters, report_statement
from cli_consumption.statusline_quota import RETENTION, WINDOW_MINUTES
from cli_consumption.storage import (
    Conversation,
    RateLimitSample,
    StatuslineQuotaObservation,
    initialize_database,
)
from cli_consumption.terminal_report import safe_label
from cli_consumption.timestamps import canonical_timestamp
from cli_consumption.usage_report import ADDITIVE, _read_snapshot

HEURISTIC_MINUTES = 300
REPORT_SCHEMA = "cli-consumption/block-report"
NOTICE = (
    "Token rates count local calls. Observed percentages and projections use "
    "provider quota samples. Heuristic blocks have no known quota."
)

_Row = TypeVar("_Row")


class BlockScanLimitError(RuntimeError):
    """A bounded consumer could not establish the active windows."""


def _bounded_rows(rows: Iterable[_Row], limit: int | None) -> Iterator[_Row]:
    for index, row in enumerate(rows):
        if limit is not None and index >= limit:
            raise BlockScanLimitError("block_scan_limit_exceeded")
        yield row


@dataclass(slots=True)
class _Block:
    start: datetime
    end: datetime
    tokens: int = 0


@dataclass(frozen=True, slots=True)
class _Observation:
    conversation: str
    window_minutes: int
    observed: datetime
    reset: datetime
    percent: float
    reason: str | None
    spend_control: bool | None


@dataclass(slots=True)
class _MeasuredBlock:
    activity: _Block
    latest: _Observation
    baseline: _Observation | None = None

    def consider(self, sample: _Observation) -> None:
        latest = self.latest
        if (
            sample.conversation == latest.conversation
            and sample.reset == latest.reset
            and sample.window_minutes == latest.window_minutes
            and sample.observed < latest.observed
        ):
            self.baseline = sample


def _projection(block: _MeasuredBlock) -> str | None:
    latest = block.latest
    if latest.percent >= 100:
        return canonical_timestamp(latest.observed)
    baseline = block.baseline
    if baseline is None or latest.percent <= baseline.percent:
        return None
    elapsed = (latest.observed - baseline.observed).total_seconds()
    seconds = (100 - latest.percent) * elapsed / (latest.percent - baseline.percent)
    if seconds >= (latest.reset - latest.observed).total_seconds():
        return None
    projected = latest.observed + timedelta(seconds=seconds)
    return (
        canonical_timestamp(projected)
        if latest.observed < projected < latest.reset
        else None
    )


def _measured_blocks(
    connection: Connection,
    filters: ReportFilters,
    instant: datetime,
    scan_limit: int | None,
) -> dict[tuple[str, str, str], _MeasuredBlock]:
    now = canonical_timestamp(instant)
    lower_bound = instant - min(
        timedelta(minutes=MAX_RATE_LIMIT_WINDOW_MINUTES),
        instant - datetime.min.replace(tzinfo=UTC),
    )
    conversations = (
        report_statement(
            connection, "conversations", filters=filters, deduplicate=False
        )
        .order_by(None)
        .subquery()
    )
    sample = RateLimitSample.__table__
    query = (
        select(conversations.c.provider, conversations.c.source_machine, sample)
        .join(conversations, conversations.c.id == sample.c.conversation_id)
        .where(sample.c.timestamp.between(canonical_timestamp(lower_bound), now))
        .order_by(
            sample.c.timestamp.desc(),
            sample.c.conversation_id.desc(),
            sample.c.sequence.desc(),
        )
        .limit(None if scan_limit is None else scan_limit + 1)
    )
    blocks: dict[tuple[str, str, str], _MeasuredBlock] = {}
    expired: set[tuple[str, str, str]] = set()
    with connection.execute(query.execution_options(yield_per=1000)) as result:
        for row in _bounded_rows(result.mappings(), scan_limit):
            key = (row["provider"], row["source_machine"], row["window"])
            if key in expired:
                continue
            if row["resets_at"] <= now:
                if key not in blocks:
                    # A newer expired observation supersedes older reset predictions.
                    expired.add(key)
                continue
            observation = _Observation(
                conversation=row["conversation_id"],
                window_minutes=row["window_minutes"],
                observed=datetime.fromisoformat(row["timestamp"]),
                reset=datetime.fromisoformat(row["resets_at"]),
                percent=row["used_percent"],
                reason=row["rate_limit_reached_type"],
                spend_control=row["spend_control_reached"],
            )
            if block := blocks.get(key):
                block.consider(observation)
            else:
                start = observation.reset - timedelta(
                    minutes=observation.window_minutes
                )
                blocks[key] = _MeasuredBlock(
                    _Block(start, observation.reset), observation
                )
    return blocks


def _local_quota_rows(
    connection: Connection, filters: ReportFilters, instant: datetime
) -> list[dict[str, Any]]:
    if (
        filters.machines
        or filters.projects
        or filters.models
        or (filters.providers and "claude" not in filters.providers)
    ):
        return []
    # Historical reports only inspect records still inside the live retention horizon.
    cutoff = canonical_timestamp(datetime.now(UTC) - RETENTION)
    now = canonical_timestamp(instant)
    sample = StatuslineQuotaObservation.__table__
    rows = []
    for window, minutes in WINDOW_MINUTES.items():
        row = (
            connection.execute(
                select(sample)
                .where(
                    sample.c.window == window, sample.c.observed_at.between(cutoff, now)
                )
                .order_by(sample.c.observed_at.desc())
                .limit(1)
            )
            .mappings()
            .first()
        )
        if row is None or row["resets_at"] <= now:
            continue
        reset = datetime.fromisoformat(row["resets_at"])
        rows.append(
            {
                "provider": "claude",
                "machine": None,
                "kind": "observed",
                "window": window,
                "window_minutes": minutes,
                "started_at": (
                    canonical_timestamp(reset - timedelta(minutes=minutes))
                    if minutes is not None
                    else None
                ),
                "ends_at": row["resets_at"],
                "observed_at": row["observed_at"],
                "used_percent": row["used_percent"],
                "tokens_per_minute": None,
                "projected_exhaustion_at": None,
                "rate_limit_reached_type": None,
                "spend_control_reached": None,
            }
        )
    return rows


def _count_activity(
    connection: Connection,
    filters: ReportFilters,
    instant: datetime,
    measured: dict[tuple[str, str, str], _MeasuredBlock],
    scan_limit: int | None,
) -> dict[tuple[str, str], _Block]:
    additive = {spec.name for spec in ADAPTER_SPECS if spec.token_semantics == ADDITIVE}
    activity_by_scope: dict[tuple[str, str], list[_Block]] = {}
    for (provider, machine, _), measured_block in measured.items():
        activity_by_scope.setdefault((provider, machine), []).append(
            measured_block.activity
        )

    calls = (
        report_statement(connection, "model_calls", filters=filters)
        .order_by(None)
        .subquery()
    )
    conversation = Conversation.__table__
    query = (
        select(
            conversation.c.provider,
            conversation.c.source_machine,
            calls.c.timestamp,
            calls.c.total_tokens,
        )
        .join(conversation, conversation.c.id == calls.c.conversation_id)
        .where(
            conversation.c.provider.in_(additive),
            calls.c.timestamp <= canonical_timestamp(instant),
        )
        .order_by(calls.c.timestamp)
        .limit(None if scan_limit is None else scan_limit + 1)
    )
    heuristic_start = None
    if scan_limit is not None:
        # A dashboard seeds heuristic blocks from recent calls. Observed windows
        # can start earlier and need their full activity to calculate the rate.
        heuristic_start = instant - min(
            timedelta(minutes=HEURISTIC_MINUTES),
            instant - datetime.min.replace(tzinfo=UTC),
        )
        scan_start = min(
            heuristic_start,
            min(
                (block.activity.start for block in measured.values()),
                default=heuristic_start,
            ),
        )
        query = query.where(calls.c.timestamp >= canonical_timestamp(scan_start))
    heuristic: dict[tuple[str, str], _Block] = {}
    with connection.execute(query.execution_options(yield_per=1000)) as result:
        for provider, machine, timestamp, tokens in _bounded_rows(result, scan_limit):
            when = datetime.fromisoformat(timestamp)
            scope = (provider, machine)
            scoped_measurements = activity_by_scope.get(scope, ())
            for measured_activity in scoped_measurements:
                if measured_activity.start <= when:
                    measured_activity.tokens += tokens
            if provider == "codex" or scoped_measurements:
                continue
            if heuristic_start is not None and when < heuristic_start:
                continue
            block = heuristic.get(scope)
            if block is None or when >= block.end:
                end = when + min(
                    timedelta(minutes=HEURISTIC_MINUTES),
                    datetime.max.replace(tzinfo=UTC) - when,
                )
                block = heuristic[scope] = _Block(when, end)
            block.tokens += tokens
    return {scope: block for scope, block in heuristic.items() if instant < block.end}


def _row(
    provider: str, machine: str, kind: str, block: _Block, instant: datetime
) -> dict[str, Any]:
    seconds = (instant - block.start).total_seconds()
    return {
        "provider": provider,
        "machine": machine,
        "kind": kind,
        "started_at": canonical_timestamp(block.start),
        "ends_at": canonical_timestamp(block.end),
        "tokens_per_minute": round(60 * block.tokens / seconds, 2) if seconds else None,
    }


def aggregate_blocks(
    engine: Engine, filters: ReportFilters, *, as_of: datetime | None = None
) -> dict[str, Any]:
    instant = as_of if as_of is not None else datetime.now(UTC)
    initialize_database(engine)
    with _read_snapshot(engine) as connection:
        rows = active_blocks_on(connection, filters, instant, include_local_quotas=True)
    return {
        "schema": REPORT_SCHEMA,
        "schema_version": 1,
        "as_of": canonical_timestamp(instant),
        "blocks": rows,
        "notice": NOTICE,
    }


def active_blocks_on(
    connection: Connection,
    filters: ReportFilters,
    instant: datetime,
    *,
    scan_limit: int | None = None,
    include_local_quotas: bool = False,
) -> list[dict[str, Any]]:
    measured = _measured_blocks(connection, filters, instant, scan_limit)
    heuristic = _count_activity(connection, filters, instant, measured, scan_limit)
    rows = []
    for (provider, machine, window), block in sorted(measured.items()):
        latest = block.latest
        rows.append(
            {
                **_row(provider, machine, "observed", block.activity, instant),
                "window": window,
                "window_minutes": latest.window_minutes,
                "observed_at": canonical_timestamp(latest.observed),
                "used_percent": latest.percent,
                "projected_exhaustion_at": _projection(block),
                "rate_limit_reached_type": latest.reason,
                "spend_control_reached": latest.spend_control,
            }
        )
    if include_local_quotas:
        rows.extend(_local_quota_rows(connection, filters, instant))
    for (provider, machine), activity in sorted(heuristic.items()):
        rows.append(
            {
                **_row(provider, machine, "heuristic", activity, instant),
                "window_minutes": HEURISTIC_MINUTES,
            }
        )
    return rows


def render_blocks(report: dict[str, Any], zone: tzinfo) -> str:
    def local(value: str) -> str:
        # A caller may explicitly query an extreme historical timestamp.
        when = datetime.fromisoformat(value)
        with suppress(OverflowError):
            when = when.astimezone(zone)
        return when.isoformat(timespec="seconds")

    lines = [f"Active blocks at {local(report['as_of'])}"]
    for row in report["blocks"]:
        source = safe_label(row["provider"])
        if row["machine"] is not None:
            source += f" / {safe_label(row['machine'])}"
        window = row.get("window")
        label = f"{window} quota" if window else "5-hour activity block"
        pace = row["tokens_per_minute"]
        speed = "n/a" if pace is None else f"{pace:,.2f}"
        start = row["started_at"]
        end = local(row["ends_at"])
        lines.extend(
            (
                f"{source} · {row['kind']} {label}",
                f"  {local(start)} to {end}" if start else f"  Resets at {end}",
                f"  Local tokens/min: {speed}",
            )
        )
        if window:
            projection = row["projected_exhaustion_at"]
            spent = row["used_percent"]
            reason = row["rate_limit_reached_type"]
            spend_control = row["spend_control_reached"]
            lines.append(
                f"  Used: {spent:g}% · observed at {local(row['observed_at'])}"
            )
            lines.append(
                f"  Projected exhaustion: {local(projection) if projection else 'n/a'}"
            )
            if reason:
                lines.append(f"  Limit reached: {reason}")
            if spend_control is not None:
                lines.append(
                    f"  Spend control reached: {'yes' if spend_control else 'no'}"
                )
    if not report["blocks"]:
        lines.append("No active blocks.")
    lines.append(NOTICE)
    return "\n".join(lines)
