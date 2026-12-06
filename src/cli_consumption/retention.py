from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from cli_consumption.otlp_storage import lock_metric_retention, retain_metrics
from cli_consumption.schema import upgrade_database
from cli_consumption.statusline_quota import RETENTION
from cli_consumption.storage import (
    FILE_CACHE_SALT_KEY,
    Conversation,
    FileParseCache,
    GitCommit,
    IngestionRun,
    MetricInterval,
    StatuslineQuotaObservation,
    Subagent,
    VendorClaudeCodeDaily,
)
from cli_consumption.timestamps import canonical_timestamp


@dataclass(frozen=True, slots=True)
class RetentionResult:
    cutoff: datetime
    conversations: int
    subagents: int
    ingestion_runs: int
    applied: bool
    git_commits: int = 0
    statusline_quota_observations: int = 0
    metric_intervals: int = 0
    vendor_claude_code_days: int = 0


def retain_before(
    engine: Engine, cutoff: datetime, *, apply: bool = False
) -> RetentionResult:
    """Preview or delete normalized metadata older than an aware UTC cutoff."""
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError("Retention cutoff must include a timezone")
    normalized = cutoff.astimezone(UTC)
    canonical_cutoff = canonical_timestamp(normalized)
    cutoff_ms = int(normalized.timestamp() * 1000)
    elapsed = normalized - datetime(1970, 1, 1, tzinfo=UTC)
    cutoff_ns = max(
        0,
        min(
            (elapsed.days * 86400 + elapsed.seconds) * 10**9
            + elapsed.microseconds * 1000,
            2**63 - 1,
        ),
    )
    conversation_filter = or_(
        Conversation.ended_at < canonical_cutoff,
        and_(
            Conversation.ended_at.is_(None),
            Conversation.started_at < canonical_cutoff,
        ),
    )
    subagent_filter = (
        func.coalesce(Subagent.updated_at_ms, Subagent.created_at_ms) < cutoff_ms
    )
    ingestion_filter = IngestionRun.ingested_at < canonical_cutoff
    git_filter = GitCommit.committed_at < canonical_cutoff
    vendor_filter = VendorClaudeCodeDaily.day < normalized.date()

    quota_filter = StatuslineQuotaObservation.observed_at < canonical_timestamp(
        datetime.now(UTC) - RETENTION
    )

    upgrade_database(engine)
    with Session(engine) as session, session.begin():
        if apply:
            lock_metric_retention(session)
        metric_intervals = session.scalar(
            select(func.count())
            .select_from(MetricInterval)
            .where(MetricInterval.end_ns < cutoff_ns)
        )
        conversations = session.scalar(
            select(func.count()).select_from(Conversation).where(conversation_filter)
        )
        subagents = session.scalar(
            select(func.count()).select_from(Subagent).where(subagent_filter)
        )
        ingestion_runs = session.scalar(
            select(func.count()).select_from(IngestionRun).where(ingestion_filter)
        )
        git_commits = session.scalar(
            select(func.count()).select_from(GitCommit).where(git_filter)
        )
        vendor_days = session.scalar(
            select(func.count()).select_from(VendorClaudeCodeDaily).where(vendor_filter)
        )
        quota_observations = session.scalar(
            select(func.count())
            .select_from(StatuslineQuotaObservation)
            .where(quota_filter)
        )
        if apply:
            session.execute(delete(StatuslineQuotaObservation).where(quota_filter))
            retain_metrics(session, cutoff_ns)
            session.execute(delete(FileParseCache))
            if engine.dialect.name == "sqlite":
                # Reject pending writes created before this retention transaction.
                session.add(
                    FileParseCache(
                        key=FILE_CACHE_SALT_KEY,
                        stamp="",
                        digest=secrets.token_hex(32),
                        read_bytes=0,
                        payload=b"",
                    )
                )
            session.execute(delete(Conversation).where(conversation_filter))
            session.execute(delete(Subagent).where(subagent_filter))
            session.execute(delete(IngestionRun).where(ingestion_filter))
            session.execute(delete(GitCommit).where(git_filter))
            session.execute(delete(VendorClaudeCodeDaily).where(vendor_filter))
    return RetentionResult(
        cutoff=normalized,
        conversations=conversations or 0,
        subagents=subagents or 0,
        ingestion_runs=ingestion_runs or 0,
        statusline_quota_observations=quota_observations or 0,
        applied=apply,
        git_commits=git_commits or 0,
        metric_intervals=metric_intervals or 0,
        vendor_claude_code_days=vendor_days or 0,
    )
