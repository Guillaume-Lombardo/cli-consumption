"""Transactional storage and reporting for minimized metric intervals."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import case, delete, exists, func, select, update
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from cli_consumption.adapters.otlp import TOKEN_KINDS
from cli_consumption.storage import (
    Conversation,
    MetricIdentity,
    MetricInterval,
    MetricRetention,
    MetricSeries,
)
from cli_consumption.usage_report import UsageQuery, aggregate_usage_on

MAX_SERIES = 50_000
MAX_INTERVALS = 1_000_000


@dataclass(frozen=True, slots=True)
class MetricPoint:
    series_id: str
    stream_key: str
    provider: str
    kind: str
    session_key: str | None
    identities: tuple[tuple[str, str], ...]
    start_ns: int
    end_ns: int
    cumulative: bool
    identified: bool
    value: int

    @property
    def key(self) -> tuple[str, int, int]:
        return self.series_id, self.start_ns, 0 if self.cumulative else self.end_ns


def session_fingerprint(provider: str, external_id: str) -> str:
    """Match canonical session UUIDs without retaining OTLP identifiers."""
    return hashlib.sha256(
        f"otlp-session-v1\0{provider}\0{external_id.lower()}".encode()
    ).hexdigest()


def lock_metric_retention(session: Session) -> int:
    # Take the single writer lock before any reads. This is a row lock on
    # PostgreSQL and a write transaction on SQLite, also across processes.
    session.execute(
        update(MetricRetention)
        .where(MetricRetention.id == 1)
        .values(cutoff_ns=MetricRetention.cutoff_ns)
    )
    return session.execute(
        select(MetricRetention.cutoff_ns).where(MetricRetention.id == 1)
    ).scalar_one()


def retain_metrics(session: Session, cutoff_ns: int) -> None:
    session.execute(
        update(MetricRetention)
        .where(MetricRetention.id == 1, MetricRetention.cutoff_ns < cutoff_ns)
        .values(cutoff_ns=cutoff_ns)
    )
    session.execute(delete(MetricInterval).where(MetricInterval.end_ns < cutoff_ns))
    session.execute(
        delete(MetricSeries).where(
            ~exists().where(MetricInterval.series_id == MetricSeries.id)
        )
    )


def store_points(engine: Engine, points: list[MetricPoint]) -> int:
    """Return the number of rejected points. Retries are successful no-ops."""
    rejected = 0
    with Session(engine) as session, session.begin():
        floor = lock_metric_retention(session)
        series_count = (
            session.scalar(select(func.count()).select_from(MetricSeries)) or 0
        )
        interval_count = (
            session.scalar(select(func.count()).select_from(MetricInterval)) or 0
        )
        for point in points:
            if point.end_ns < floor:
                rejected += 1
                continue
            existing = session.get(MetricInterval, point.key)
            unknown_start = point.cumulative and point.start_ns == point.end_ns
            if existing is not None:
                if unknown_start:
                    if existing.baseline is None and point.value <= existing.value:
                        existing.baseline = point.value
                    elif existing.baseline != point.value:
                        rejected += 1
                    continue
                if not point.cumulative or point.end_ns <= existing.end_ns:
                    # An older cumulative observation is already represented by the
                    # current run. An identical end time may only replay its value.
                    if (
                        point.end_ns == existing.end_ns
                        and point.value != existing.value
                    ):
                        rejected += 1
                    continue
                if point.value < existing.value:
                    rejected += 1
                    continue
            if point.identified:
                # Distinct overlapping intervals cannot be added safely, including
                # when a client switches temporality while the same stream is active.
                overlap = (
                    select(MetricInterval.start_ns)
                    .where(
                        MetricInterval.series_id == point.series_id,
                        MetricInterval.start_ns < point.end_ns,
                        MetricInterval.end_ns > point.start_ns,
                    )
                    .limit(1)
                )
                if existing is not None:
                    overlap = overlap.where(
                        (MetricInterval.start_ns != point.start_ns)
                        | (MetricInterval.delta_end_ns != 0)
                    )
                if session.scalar(overlap) is not None:
                    rejected += 1
                    continue
            if existing is not None:
                existing.end_ns = point.end_ns
                existing.value = point.value
                continue
            if interval_count >= MAX_INTERVALS:
                rejected += 1
                continue
            series = session.get(MetricSeries, point.series_id)
            if series is None:
                if series_count >= MAX_SERIES:
                    rejected += 1
                    continue
                session.add(
                    MetricSeries(
                        id=point.series_id,
                        stream_key=point.stream_key,
                        provider=point.provider,
                        kind=point.kind,
                        session_key=point.session_key,
                    )
                )
                session.flush()
                session.add_all(
                    MetricIdentity(series_id=point.series_id, kind=kind, value=value)
                    for kind, value in point.identities
                )
                series_count += 1
            session.add(
                MetricInterval(
                    series_id=point.series_id,
                    start_ns=point.start_ns,
                    delta_end_ns=point.key[2],
                    end_ns=point.end_ns,
                    value=point.value,
                    baseline=point.value
                    if point.cumulative and (unknown_start or point.start_ns < floor)
                    else None,
                )
            )
            interval_count += 1
    return rejected


def _token_total(provider: str, counters: dict[str, int]) -> int:
    if provider == "gemini":
        # Prompt includes cache reads. Tool prompts and thoughts contribute
        # separately to Gemini's total.
        return sum(
            counters.get(kind, 0)
            for kind in (
                "input_tokens",
                "output_tokens",
                "reasoning_tokens",
                "tool_tokens",
            )
        )
    return sum(counters.values())


def _codex_token_totals(connection: Connection) -> dict[str | None, int]:
    kind = MetricSeries.kind
    amount = MetricInterval.value - func.coalesce(MetricInterval.baseline, 0)
    total_kind = kind == "total_tokens"
    component_kinds = kind.in_(("input_tokens", "output_tokens"))
    total_end = func.max(case((total_kind, MetricInterval.end_ns)))
    component_end = func.max(case((component_kinds, MetricInterval.end_ns)))
    # A stale cumulative total must leave room for newer component observations.
    canonical_total = case(
        (
            component_end.is_(None) | (total_end >= component_end),
            func.max(case((total_kind, amount))),
        ),
    )
    component_total = func.sum(case((component_kinds, amount), else_=0))
    intervals = (
        select(
            MetricSeries.session_key,
            func.coalesce(canonical_total, component_total).label("total"),
        )
        .join(MetricInterval, MetricInterval.series_id == MetricSeries.id)
        .where(
            MetricSeries.provider == "codex",
            kind.in_(("total_tokens", "input_tokens", "output_tokens")),
        )
        .group_by(
            MetricSeries.session_key,
            MetricSeries.stream_key,
            MetricInterval.start_ns,
            MetricInterval.delta_end_ns,
        )
        .subquery()
    )
    return {
        session: int(total)
        for session, total in connection.execute(
            select(intervals.c.session_key, func.sum(intervals.c.total)).group_by(
                intervals.c.session_key
            )
        )
    }


def metric_summary(connection: Connection) -> dict[str, object]:
    """Report retained metrics and file-authoritative totals without identities."""
    linked = defaultdict[str, dict[str, int]](dict)
    unlinked = defaultdict[str, dict[str, int]](dict)
    activity = defaultdict[str, dict[str, int]](dict)
    file_tokens = aggregate_usage_on(
        connection, UsageQuery(group_periods=False)
    ).totals.tokens
    file_providers = set(connection.scalars(select(Conversation.provider).distinct()))
    statement = (
        select(
            MetricSeries.provider,
            MetricSeries.kind,
            MetricSeries.session_key,
            func.sum(MetricInterval.value - func.coalesce(MetricInterval.baseline, 0)),
        )
        .join(MetricInterval, MetricInterval.series_id == MetricSeries.id)
        .group_by(MetricSeries.provider, MetricSeries.kind, MetricSeries.session_key)
        .order_by(MetricSeries.provider, MetricSeries.kind)
    )
    observations = connection.execute(statement).all()
    candidates = {
        key
        for provider, kind, key, _ in observations
        if key is not None and kind in TOKEN_KINDS and provider in file_providers
    }
    matching_sessions: set[str] = set()
    if candidates:
        sessions = (
            select(Conversation.provider, Conversation.external_id)
            .where(
                Conversation.provider.in_(
                    {
                        provider
                        for provider, _, key, _ in observations
                        if key in candidates
                    }
                ),
                func.length(Conversation.external_id) == 36,
            )
            .execution_options(yield_per=1000)
        )
        for provider, external_id in connection.execute(sessions):
            key = session_fingerprint(provider, external_id)
            if key in candidates:
                matching_sessions.add(key)
    for provider, kind, session_key, total in observations:
        if kind not in TOKEN_KINDS:
            activity[provider][kind] = activity[provider].get(kind, 0) + int(total)
        elif session_key not in matching_sessions:
            destination = (
                unlinked
                if session_key is None and provider in file_providers
                else linked
            )
            destination[provider][kind] = destination[provider].get(kind, 0) + int(
                total
            )
    otlp_total = sum(
        _token_total(provider, counters)
        for provider, counters in linked.items()
        if provider != "codex"
    )
    if "codex" in linked:
        otlp_total += sum(
            total
            for session, total in _codex_token_totals(connection).items()
            if session not in matching_sessions
            and (session is not None or "codex" not in file_providers)
        )
    file_total = file_tokens.total if file_tokens is not None else None
    return {
        "file_tokens": file_total,
        "otlp_tokens": dict(linked),
        "otlp_token_total": otlp_total,
        "total_tokens": (file_total or 0) + otlp_total,
        "otlp_tokens_with_unknown_overlap": dict(unlinked),
        "otlp_activity": dict(activity),
    }
