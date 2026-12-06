from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote_from_bytes

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Select,
    String,
    Table,
    Text,
    case,
    create_engine,
    delete,
    event,
    func,
    select,
    update,
)
from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import (
    DeclarativeBase,
    InstrumentedAttribute,
    Mapped,
    Session,
    mapped_column,
)
from sqlalchemy.pool import NullPool

from cli_consumption.copy_rank import (
    COPY_EVIDENCE_FIELDS,
    TERMINAL_TOOL_OUTCOMES,
    TERMINAL_TURN_STATES,
    CopyRank,
    copy_rank,
    latest_turn_rank,
    terminal_tool_count,
)
from cli_consumption.models import (
    Snapshot,
    SnapshotPayload,
    SnapshotValidationError,
    merge_tool_outcome,
)
from cli_consumption.schema import upgrade_database
from cli_consumption.statusline_quota import MAX_SPEND_PERCENT, QUOTA_TABLE
from cli_consumption.timestamps import canonical_timestamp


class MissingOptionalDependencyError(RuntimeError):
    """Raised when a selected database backend is not installed."""


class Base(DeclarativeBase):
    pass


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(512), primary_key=True)
    provider: Mapped[str] = mapped_column(String(64), index=True)
    external_id: Mapped[str] = mapped_column(String(512), index=True)
    source_machine: Mapped[str] = mapped_column(String(255), index=True)
    project: Mapped[str] = mapped_column(String(512), index=True)
    project_source: Mapped[str] = mapped_column(String(32))
    started_at: Mapped[str | None] = mapped_column(String(64), index=True)
    ended_at: Mapped[str | None] = mapped_column(String(64), index=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(255))
    models_json: Mapped[str] = mapped_column(Text)
    iterations: Mapped[int] = mapped_column(Integer)
    model_calls: Mapped[int] = mapped_column(Integer)
    tool_calls: Mapped[int] = mapped_column(Integer)
    compactions: Mapped[int] = mapped_column(Integer)
    event_count: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(BigInteger)
    cached_input_tokens: Mapped[int] = mapped_column(BigInteger)
    cache_write_input_tokens: Mapped[int] = mapped_column(BigInteger)
    uncached_input_tokens: Mapped[int] = mapped_column(BigInteger)
    output_tokens: Mapped[int] = mapped_column(BigInteger)
    reasoning_output_tokens: Mapped[int] = mapped_column(BigInteger)
    visible_output_tokens: Mapped[int] = mapped_column(BigInteger)
    unattributed_tokens: Mapped[int] = mapped_column(BigInteger)
    total_tokens: Mapped[int] = mapped_column(BigInteger)
    normalization_version: Mapped[int | None] = mapped_column(Integer)


class Turn(Base):
    __tablename__ = "turns"

    id: Mapped[str] = mapped_column(String(1024), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    external_id: Mapped[str] = mapped_column(String(512))
    started_at: Mapped[str | None] = mapped_column(String(64), index=True)
    ended_at: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32))
    duration_ms: Mapped[int | None] = mapped_column(BigInteger)
    time_to_first_token_ms: Mapped[int | None] = mapped_column(BigInteger)
    model_calls: Mapped[int] = mapped_column(Integer)
    tool_calls: Mapped[int] = mapped_column(Integer)
    input_tokens: Mapped[int] = mapped_column(BigInteger)
    cached_input_tokens: Mapped[int] = mapped_column(BigInteger)
    cache_write_input_tokens: Mapped[int] = mapped_column(BigInteger)
    uncached_input_tokens: Mapped[int] = mapped_column(BigInteger)
    output_tokens: Mapped[int] = mapped_column(BigInteger)
    reasoning_output_tokens: Mapped[int] = mapped_column(BigInteger)
    visible_output_tokens: Mapped[int] = mapped_column(BigInteger)
    unattributed_tokens: Mapped[int] = mapped_column(BigInteger)
    total_tokens: Mapped[int] = mapped_column(BigInteger)


class ModelCall(Base):
    __tablename__ = "model_calls"

    id: Mapped[str] = mapped_column(String(1024), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    turn_id: Mapped[str | None] = mapped_column(String(1024), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    timestamp: Mapped[str | None] = mapped_column(String(64), index=True)
    model: Mapped[str] = mapped_column(String(255), index=True)
    input_tokens: Mapped[int] = mapped_column(BigInteger)
    cached_input_tokens: Mapped[int] = mapped_column(BigInteger)
    cache_write_input_tokens: Mapped[int] = mapped_column(BigInteger)
    uncached_input_tokens: Mapped[int] = mapped_column(BigInteger)
    output_tokens: Mapped[int] = mapped_column(BigInteger)
    reasoning_output_tokens: Mapped[int] = mapped_column(BigInteger)
    visible_output_tokens: Mapped[int] = mapped_column(BigInteger)
    unattributed_tokens: Mapped[int] = mapped_column(BigInteger)
    total_tokens: Mapped[int] = mapped_column(BigInteger)
    # Revision 0008: subset of cache_write_input_tokens with a one-hour lifetime;
    # null when the provider does not report a cache-write duration breakdown.
    cache_write_1h_input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    # Revision 0009: SHA-256 digest shared by copies of one provider response
    # (ADR 0010); reporting counts one call per key. Null keys are always counted.
    dedup_key: Mapped[str | None] = mapped_column(String(64), index=True)


class ToolCall(Base):
    __tablename__ = "tool_calls"

    id: Mapped[str] = mapped_column(String(1024), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    turn_id: Mapped[str | None] = mapped_column(String(1024), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    timestamp: Mapped[str | None] = mapped_column(String(64), index=True)
    tool_name: Mapped[str] = mapped_column(String(512), index=True)
    outer_tool_name: Mapped[str] = mapped_column(String(512))
    outcome: Mapped[str | None] = mapped_column(String(16))
    outcome_source: Mapped[str | None] = mapped_column(String(32))


class WorkItem(Base):
    """A content-free provider activity interval within a conversation."""

    __tablename__ = "work_items"

    id: Mapped[str] = mapped_column(String(1024), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    turn_id: Mapped[str | None] = mapped_column(String(1024), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(64), index=True)
    tool_name: Mapped[str | None] = mapped_column(String(512), index=True)
    started_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    completed_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    duration_ms: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(32), index=True)


class ContextSample(Base):
    """Context-window pressure reported for one provider model-usage event."""

    __tablename__ = "context_samples"

    id: Mapped[str] = mapped_column(String(1024), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    turn_id: Mapped[str | None] = mapped_column(String(1024), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    timestamp: Mapped[str | None] = mapped_column(String(64), index=True)
    input_tokens: Mapped[int] = mapped_column(BigInteger)
    context_window_tokens: Mapped[int] = mapped_column(BigInteger)


class TurnSetting(Base):
    """Last effective provider configuration observed for a turn."""

    __tablename__ = "turn_settings"

    id: Mapped[str] = mapped_column(String(1024), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    turn_id: Mapped[str] = mapped_column(String(1024), index=True)
    model: Mapped[str | None] = mapped_column(String(255), index=True)
    effort: Mapped[str | None] = mapped_column(String(64), index=True)
    collaboration_mode: Mapped[str | None] = mapped_column(String(64), index=True)
    service_tier: Mapped[str | None] = mapped_column(String(64), index=True)
    context_window_tokens: Mapped[int | None] = mapped_column(BigInteger)


class CompactionEvent(Base):
    """A timestamped context compaction without replacement content or window IDs."""

    __tablename__ = "compaction_events"

    id: Mapped[str] = mapped_column(String(1024), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    turn_id: Mapped[str | None] = mapped_column(String(1024), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    timestamp: Mapped[str | None] = mapped_column(String(64), index=True)


class RateLimitSample(Base):
    """One provider-reported window owned by the selected conversation copy."""

    __tablename__ = "rate_limit_samples"
    __table_args__ = (
        CheckConstraint(
            "sequence BETWEEN 1 AND 250000", name="ck_rate_limit_sample_sequence"
        ),
        CheckConstraint(
            "\"window\" IN ('primary', 'secondary')", name="ck_rate_limit_sample_window"
        ),
        CheckConstraint(
            "window_minutes BETWEEN 1 AND 527040", name="ck_rate_limit_sample_minutes"
        ),
        CheckConstraint(
            "used_percent BETWEEN 0 AND 100", name="ck_rate_limit_sample_percent"
        ),
        CheckConstraint("resets_at >= timestamp", name="ck_rate_limit_sample_time"),
        CheckConstraint(
            "rate_limit_reached_type IN ('rate-limit', 'credits', 'usage-limit')",
            name="ck_rate_limit_sample_reason",
        ),
    )

    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    window: Mapped[str] = mapped_column(String(16))
    window_minutes: Mapped[int] = mapped_column(Integer)
    used_percent: Mapped[float] = mapped_column(Float)
    timestamp: Mapped[str] = mapped_column(String(64), index=True)
    resets_at: Mapped[str] = mapped_column(String(64))
    rate_limit_reached_type: Mapped[str | None] = mapped_column(String(16))
    spend_control_reached: Mapped[bool | None] = mapped_column(Boolean)


class GitCommit(Base):
    """Content-free counters of one commit, counted once per project label.

    The fingerprint is a truncated, domain-separated SHA-256 of the commit
    identifier, so clones of one repository converge on a single row (ADR 0014).
    """

    __tablename__ = "git_commits"
    __table_args__ = (
        CheckConstraint("length(fingerprint) = 32", name="ck_git_commit_fingerprint"),
        CheckConstraint(
            "additions BETWEEN 0 AND 1000000000", name="ck_git_commit_additions"
        ),
        CheckConstraint(
            "deletions BETWEEN 0 AND 1000000000", name="ck_git_commit_deletions"
        ),
        CheckConstraint(
            "files_changed BETWEEN 0 AND 10000000", name="ck_git_commit_files"
        ),
    )

    project: Mapped[str] = mapped_column(String(512), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(32), primary_key=True)
    committed_at: Mapped[str] = mapped_column(String(64), index=True)
    additions: Mapped[int] = mapped_column(BigInteger)
    deletions: Mapped[int] = mapped_column(BigInteger)
    files_changed: Mapped[int] = mapped_column(Integer)
    author_identity: Mapped[str | None] = mapped_column(String(332))


class StatuslineQuotaObservation(Base):
    """One local Claude Code observation per minute and quota window."""

    __tablename__ = QUOTA_TABLE
    __table_args__ = (
        Index("ix_statusline_quota_window_observed_at", "window", "observed_at"),
        CheckConstraint(
            "\"window\" IN ('5h', '7d', 'spend')", name="ck_statusline_quota_window"
        ),
        CheckConstraint(
            "used_percent BETWEEN 0 AND CASE WHEN \"window\" = 'spend' "
            f"THEN {MAX_SPEND_PERCENT} ELSE 100 END",
            name="ck_statusline_quota_percent",
        ),
        CheckConstraint(
            "minute <= observed_at AND observed_at < resets_at",
            name="ck_statusline_quota_time",
        ),
    )

    minute: Mapped[str] = mapped_column(String(64), primary_key=True)
    window: Mapped[str] = mapped_column(String(16), primary_key=True)
    observed_at: Mapped[str] = mapped_column(String(64), index=True)
    used_percent: Mapped[float] = mapped_column(Float)
    resets_at: Mapped[str] = mapped_column(String(64))


class MetricSeries(Base):
    __tablename__ = "metric_series"
    __table_args__ = (
        CheckConstraint("length(id) = 64", name="ck_metric_series_id"),
        CheckConstraint(
            "session_key IS NULL OR length(session_key) = 64",
            name="ck_metric_series_session",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(32))
    stream_key: Mapped[str] = mapped_column(String(64))
    session_key: Mapped[str | None] = mapped_column(String(64))


class MetricIdentity(Base):
    __tablename__ = "metric_identities"

    series_id: Mapped[str] = mapped_column(
        ForeignKey("metric_series.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    value: Mapped[str] = mapped_column(String(260))


class MetricInterval(Base):
    __tablename__ = "metric_intervals"
    __table_args__ = (
        CheckConstraint(
            "start_ns > 0 AND end_ns >= start_ns "
            "AND (delta_end_ns = 0 OR (delta_end_ns = end_ns AND end_ns > start_ns))",
            name="ck_metric_interval_times",
        ),
        CheckConstraint(
            "baseline IS NULL OR (delta_end_ns = 0 AND baseline BETWEEN 0 AND value)",
            name="ck_metric_interval_baseline",
        ),
        CheckConstraint(
            "value BETWEEN 0 AND 1000000000000", name="ck_metric_interval_value"
        ),
    )

    series_id: Mapped[str] = mapped_column(
        ForeignKey("metric_series.id", ondelete="CASCADE"), primary_key=True
    )
    start_ns: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # Delta windows store their end in the key. A cumulative run uses zero.
    delta_end_ns: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    end_ns: Mapped[int] = mapped_column(BigInteger, index=True)
    value: Mapped[int] = mapped_column(BigInteger)
    baseline: Mapped[int | None] = mapped_column(BigInteger)


class MetricRetention(Base):
    __tablename__ = "metric_retention"
    __table_args__ = (CheckConstraint("id = 1", name="ck_metric_retention_singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    cutoff_ns: Mapped[int] = mapped_column(BigInteger)


class MetricWriteBudget(Base):
    """Rolling write budget per non-secret metrics client label."""

    __tablename__ = "metric_write_budget"
    __table_args__ = (
        CheckConstraint(
            "length(client) BETWEEN 1 AND 32", name="ck_metric_write_budget_client"
        ),
    )

    client: Mapped[str] = mapped_column(String(32), primary_key=True)
    second: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    intervals: Mapped[int] = mapped_column(Integer)
    series: Mapped[int] = mapped_column(Integer)


class Subagent(Base):
    __tablename__ = "subagents"

    id: Mapped[str] = mapped_column(String(1024), primary_key=True)
    provider: Mapped[str] = mapped_column(String(64), index=True)
    source_machine: Mapped[str] = mapped_column(String(255), index=True)
    parent_thread_id: Mapped[str] = mapped_column(String(512), index=True)
    child_thread_id: Mapped[str] = mapped_column(String(512), index=True)
    status: Mapped[str] = mapped_column(String(64), index=True)
    created_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    updated_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    agent_role: Mapped[str] = mapped_column(String(255))
    tokens_used: Mapped[int | None] = mapped_column(BigInteger)


class SubagentScope(Base):
    """Internal replay guard for graph replacement."""

    __tablename__ = "subagent_scopes"

    provider: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_machine: Mapped[str] = mapped_column(String(255), primary_key=True)
    # Retained for schema compatibility with previous writers.
    lock_version: Mapped[int] = mapped_column(BigInteger)


class IngestionRun(Base):
    __tablename__ = "ingestion_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    provider: Mapped[str] = mapped_column(String(64), index=True)
    ingested_at: Mapped[str] = mapped_column(String(64), index=True)
    conversations_received: Mapped[int] = mapped_column(Integer)
    conversations_written: Mapped[int] = mapped_column(Integer)
    conversations_skipped: Mapped[int] = mapped_column(Integer)
    malformed_records: Mapped[int] = mapped_column(Integer)
    duplicate_conversations: Mapped[int] = mapped_column(Integer)


class SyncReceipt(Base):
    """Opaque replay key linked to one completed remote ingestion."""

    __tablename__ = "sync_receipts"

    idempotency_key: Mapped[str] = mapped_column(String(36), primary_key=True)
    ingestion_run_id: Mapped[str] = mapped_column(
        ForeignKey("ingestion_runs.id", ondelete="CASCADE"), index=True
    )


class DashboardLayout(Base):
    """Singleton presentation preference for the current dashboard operator."""

    __tablename__ = "dashboard_layouts"
    __table_args__ = (
        CheckConstraint(
            "revision >= 1 AND revision <= 9223372036854775807",
            name="ck_dashboard_layouts_revision",
        ),
    )

    owner_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    layout_json: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(BigInteger)


class FileParseCache(Base):
    """Disposable local normalization fragments, excluded from reporting tables."""

    __tablename__ = "file_parse_cache"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    stamp: Mapped[str] = mapped_column(String(64))
    digest: Mapped[str] = mapped_column(String(64))
    read_bytes: Mapped[int] = mapped_column(Integer)
    payload: Mapped[bytes] = mapped_column(LargeBinary)


FILE_CACHE_SALT_KEY = "salt"


class VendorClaudeCodeDaily(Base):
    """Validated organization-wide totals and opt-in per-user aggregates."""

    __tablename__ = "vendor_claude_code_daily"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    totals: Mapped[dict[str, object]] = mapped_column(JSON)
    identities: Mapped[dict[str, object] | None] = mapped_column(
        JSON(none_as_null=True)
    )


class VendorClaudeCodeOrganization(Base):
    """Keep the Console organization binding independently of report retention."""

    __tablename__ = "vendor_claude_code_organization"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_vendor_claude_code_single_organization"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    fingerprint: Mapped[str] = mapped_column(String(64))


TABLES = {
    "conversations": Conversation,
    "turns": Turn,
    "model_calls": ModelCall,
    "tool_calls": ToolCall,
    "work_items": WorkItem,
    "context_samples": ContextSample,
    "turn_settings": TurnSetting,
    "compaction_events": CompactionEvent,
    "subagents": Subagent,
    "ingestion_runs": IngestionRun,
}

# Bound on identifiers bound into one IN clause on SQLite and PostgreSQL.
_ID_CHUNK = 500

SCHEMA_TABLES = {
    **TABLES,
    "subagent_scopes": SubagentScope,
    "sync_receipts": SyncReceipt,
    "dashboard_layouts": DashboardLayout,
    "file_parse_cache": FileParseCache,
    "rate_limit_samples": RateLimitSample,
    "git_commits": GitCommit,
    QUOTA_TABLE: StatuslineQuotaObservation,
    "metric_series": MetricSeries,
    "metric_identities": MetricIdentity,
    "metric_intervals": MetricInterval,
    "metric_retention": MetricRetention,
    "metric_write_budget": MetricWriteBudget,
    "vendor_claude_code_daily": VendorClaudeCodeDaily,
    "vendor_claude_code_organization": VendorClaudeCodeOrganization,
}


@dataclass(frozen=True, slots=True)
class IngestionResult:
    run_id: str | None
    received: int
    written: int
    skipped: int


def normalize_database_url(value: str | Path, *, create_parent: bool = True) -> str:
    raw = str(value)
    if "://" in raw:
        return raw
    path = Path(raw).expanduser().resolve()
    if create_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{path}"


def create_database_engine(
    database: str | Path, *, existing_sqlite_file: str | None = None
) -> Engine:
    """Create an engine; ``existing_sqlite_file`` opens that file without creating it.

    The file is opened read-write through SQLite's ``mode=rw`` URI, which fails
    with ``SQLITE_CANTOPEN`` instead of creating a missing file. ``database`` is
    still parsed, so malformed SQLite URL arguments keep failing.
    """
    if existing_sqlite_file is not None:
        raw = str(database)
        name = quote_from_bytes(os.fsencode(existing_sqlite_file))
        target = (
            f"file://{name}?mode=rw" if name.startswith("/") else f"file:{name}?mode=rw"
        )
        engine = create_engine(raw if "://" in raw else "sqlite://", poolclass=NullPool)

        @event.listens_for(engine, "do_connect")
        def _open_without_creating(
            _dialect: Any, _record: Any, cargs: list[Any], cparams: dict[str, Any]
        ) -> None:
            # Keep the parsed driver arguments; only the file name and URI mode change.
            cargs[:] = [target]
            cparams["uri"] = True

        _enable_sqlite_foreign_keys(engine)
        return engine
    url = normalize_database_url(database)
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url.removeprefix("postgresql://")
    if url.startswith("postgresql+psycopg://"):
        try:
            import psycopg  # noqa: F401
        except (ImportError, ModuleNotFoundError):
            raise MissingOptionalDependencyError(
                "PostgreSQL support requires optional dependencies; "
                "install cli-consumption[postgres]"
            ) from None
    engine = (
        create_engine(url, poolclass=NullPool)
        if url.startswith("sqlite:")
        else create_engine(url)
    )
    if url.startswith("sqlite:"):
        _enable_sqlite_foreign_keys(engine)
    return engine


def _enable_sqlite_foreign_keys(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection: Any, _: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def create_postgresql_readiness_engine(
    database_url: URL,
    *,
    connect_timeout_seconds: int,
    statement_timeout_ms: int,
    lock_timeout_ms: int,
) -> Engine:
    """Create an isolated, unpooled PostgreSQL engine for readiness only."""
    if database_url.drivername != "postgresql+psycopg":
        raise ValueError("Readiness engine requires PostgreSQL")
    options = (
        f"-c statement_timeout={statement_timeout_ms} -c lock_timeout={lock_timeout_ms}"
    )
    return create_engine(
        database_url,
        poolclass=NullPool,
        connect_args={
            "connect_timeout": connect_timeout_seconds,
            "options": options,
        },
    )


def initialize_database(engine: Engine) -> None:
    upgrade_database(engine)


def ingest_snapshot(
    engine: Engine,
    snapshot: Snapshot,
    *,
    idempotency_key: str | None = None,
    record_unchanged: bool = True,
    authoritative_subagent_scopes: frozenset[tuple[str, str]] | None = None,
) -> IngestionResult:
    """Idempotently store one snapshot.

    Subagent relationships follow their provider's ownership (ADR 0011). A
    child-owned relationship is replaced together with the stored copy of its child
    conversation, so any snapshot, whole or partial, applies the same rule. A
    scope-owned graph is replaced per provider/source machine under the freshness
    rules of ADR 0003; ``authoritative_subagent_scopes`` overrides which of those
    graphs the snapshot may replace and must be empty for child-owned providers.
    A local no-op can omit the ingestion run. Idempotent uploads always need
    a durable receipt.
    """
    snapshot = validate_snapshot(snapshot)
    child_owned = _subagents_owned_by_child(snapshot.provider)
    if snapshot.partial:
        # A partial batch (ADR 0012) cannot prove whole-collection freshness, so it
        # never replaces a scope-owned graph and cannot carry scope-owned edges.
        if authoritative_subagent_scopes or (not child_owned and snapshot.subagents):
            raise SnapshotValidationError()
        authoritative_subagent_scopes = frozenset()
    if child_owned and authoritative_subagent_scopes:
        raise SnapshotValidationError()
    if authoritative_subagent_scopes is not None and any(
        provider != snapshot.provider
        or not isinstance(source_machine, str)
        or not 1 <= len(source_machine) <= 255
        for provider, source_machine in authoritative_subagent_scopes
    ):
        raise SnapshotValidationError()
    initialize_database(engine)
    if idempotency_key is not None:
        idempotency_key = _canonical_idempotency_key(idempotency_key)
        if previous := _replayed_ingestion(engine, idempotency_key):
            return previous
    run_id = str(uuid.uuid4())
    written = 0
    conversation_groups = (
        _group(snapshot.conversations, key="external_id").values()
        if child_owned
        else ([record] for record in snapshot.conversations)
    )
    skipped = 0
    repaired_metadata = False
    turns_by_conversation = _group(snapshot.turns)
    tools_by_conversation = _group(snapshot.tool_calls)
    rank_tool_outcomes = snapshot.provider == "antigravity"

    def incoming_rank(record: dict[str, Any]) -> CopyRank:
        return copy_rank(
            record,
            latest_turn_rank(turns_by_conversation.get(record["id"], ())),
            terminal_tool_count(tools_by_conversation.get(record["id"], ()))
            if rank_tool_outcomes
            else 0,
        )

    calls_by_conversation = _group(snapshot.model_calls)
    work_by_conversation = _group(snapshot.work_items)
    context_by_conversation = _group(snapshot.context_samples)
    settings_by_conversation = _group(snapshot.turn_settings)
    compactions_by_conversation = _group(snapshot.compaction_events)
    limits_by_conversation = _group(snapshot.rate_limit_samples)
    inferred_subagent_scopes = {
        (snapshot.provider, str(record["source_machine"]))
        for record in (*snapshot.conversations, *snapshot.subagents)
    }
    # Child-owned relationships never replace a scope graph.
    subagent_scopes = (
        inferred_subagent_scopes
        if authoritative_subagent_scopes is None or child_owned
        else set(authoritative_subagent_scopes)
    )
    # (source machine, external ID) -> whether this snapshot's copy was written (True)
    # or has exactly the stored rank (False). Only populated for child ownership.
    child_copies: dict[tuple[str, str], bool] = {}
    stale_subagent_scopes: set[tuple[str, str]] = set()
    richer_subagent_scopes: set[tuple[str, str]] = set()
    try:
        with Session(engine) as session, session.begin():
            if engine.dialect.name == "sqlite":
                # Acquire the writer lock before inspecting copy and graph freshness.
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            elif snapshot.conversations or subagent_scopes:
                # The lock also covers graph-only snapshots and first inserts.
                # Compare against a fresh view after acquiring it.
                session.connection(
                    execution_options={"isolation_level": "READ COMMITTED"}
                )
                session.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            func.hashtext("cli-consumption:subagent-ingestion"),
                            func.hashtext(snapshot.provider),
                        )
                    )
                )
            initial_subagent_scopes = {
                scope
                for scope in subagent_scopes
                if session.get(SubagentScope, scope) is None
            }
            for copies in conversation_groups:
                record = copies[0]
                existing = (
                    _stored_child(
                        session, snapshot.provider, str(record["external_id"])
                    )
                    if child_owned
                    else session.get(
                        Conversation, str(record["id"]), with_for_update=True
                    )
                )
                if len(copies) > 1:
                    # Prefer the stored machine on ties so its exact copy can
                    # repair a missing relationship even in a mixed snapshot.
                    record = max(
                        copies,
                        key=lambda copy: (
                            incoming_rank(copy),
                            existing is not None
                            and copy["source_machine"] == existing.source_machine,
                        ),
                    )
                    skipped += len(copies) - 1
                source_id = str(record["id"])
                if (
                    child_owned
                    and existing is None
                    and session.get(Conversation, source_id) is not None
                ):
                    raise SnapshotValidationError()
                if existing is not None and (
                    existing.provider != snapshot.provider
                    or existing.external_id != record["external_id"]
                ):
                    raise SnapshotValidationError()
                conversation_id = existing.id if existing is not None else source_id
                rate_limits = limits_by_conversation.get(source_id, [])
                scope = (snapshot.provider, str(record["source_machine"]))
                candidate_rank = incoming_rank(record)
                existing_rank = None
                if existing is not None:
                    existing_rank = copy_rank(
                        {
                            **{
                                field: getattr(existing, field)
                                for field in COPY_EVIDENCE_FIELDS
                            },
                            "content_hash": existing.content_hash,
                        }
                    )
                    if existing_rank[0] == candidate_rank[0]:
                        counts = session.execute(
                            _latest_turn_counts_for(existing.id)
                        ).one_or_none()
                        turn_rank = (
                            (counts[0], counts[1]) if counts is not None else (0, 0)
                        )
                        terminal_tools = 0
                        if rank_tool_outcomes and turn_rank == candidate_rank[1]:
                            terminal_tools = (
                                session.scalar(
                                    select(func.count())
                                    .select_from(ToolCall)
                                    .where(
                                        ToolCall.conversation_id == existing.id,
                                        ToolCall.outcome.in_(TERMINAL_TOOL_OUTCOMES),
                                    )
                                )
                                or 0
                            )
                        existing_rank = (
                            existing_rank[0],
                            turn_rank,
                            terminal_tools,
                            existing.content_hash,
                        )
                # Equal-count usage updates cannot authorize replacing a whole graph.
                if not child_owned and existing is not None:
                    if existing.event_count > record["event_count"]:
                        stale_subagent_scopes.add(scope)
                    elif existing.event_count < record["event_count"]:
                        richer_subagent_scopes.add(scope)
                if existing_rank is not None and existing_rank >= candidate_rank:
                    skipped += 1
                    if existing is not None and existing_rank == candidate_rank:
                        repaired_metadata |= _fill_missing_dedup_keys(
                            session,
                            existing.id,
                            calls_by_conversation.get(source_id, []),
                        )
                        if snapshot.provider == "opencode":
                            repaired_metadata |= _reconcile_tool_outcomes(
                                session,
                                existing.id,
                                tools_by_conversation.get(source_id, []),
                            )
                        if rate_limits and not session.scalar(
                            select(1)
                            .where(RateLimitSample.conversation_id == conversation_id)
                            .limit(1)
                        ):
                            # An exact copy can restore observations after a
                            # downgrade or a transfer from an older client.
                            _add_rate_limits(session, conversation_id, rate_limits)
                            repaired_metadata = True
                        # An equal-ranked copy can repair its missing relationship
                        # only when it comes from the stored source machine.
                        if child_owned and existing.source_machine == scope[1]:
                            child_copies[(scope[1], str(record["external_id"]))] = False
                    continue
                candidate = _conversation_from_record({**record, "id": conversation_id})
                if existing is None:
                    # Other providers use different advisory locks. Claim a new
                    # ID with INSERT so a concurrent owner cannot be overwritten.
                    session.add(candidate)
                else:
                    for child in (
                        ModelCall,
                        ToolCall,
                        WorkItem,
                        ContextSample,
                        TurnSetting,
                        CompactionEvent,
                        RateLimitSample,
                        Turn,
                    ):
                        session.execute(
                            delete(child).where(
                                child.conversation_id == conversation_id
                            )
                        )
                    session.merge(candidate)
                session.flush()
                for turn in turns_by_conversation.get(source_id, []):
                    session.add(Turn(**{**turn, "conversation_id": conversation_id}))
                for call in calls_by_conversation.get(source_id, []):
                    session.add(
                        ModelCall(**{**call, "conversation_id": conversation_id})
                    )
                for tool in tools_by_conversation.get(source_id, []):
                    session.add(
                        ToolCall(**{**tool, "conversation_id": conversation_id})
                    )
                for work_item in work_by_conversation.get(source_id, []):
                    session.add(
                        WorkItem(**{**work_item, "conversation_id": conversation_id})
                    )
                for sample in context_by_conversation.get(source_id, []):
                    session.add(
                        ContextSample(**{**sample, "conversation_id": conversation_id})
                    )
                for setting in settings_by_conversation.get(source_id, []):
                    session.add(
                        TurnSetting(**{**setting, "conversation_id": conversation_id})
                    )
                for compaction in compactions_by_conversation.get(source_id, []):
                    session.add(
                        CompactionEvent(
                            **{**compaction, "conversation_id": conversation_id}
                        )
                    )
                _add_rate_limits(session, conversation_id, rate_limits)
                written += 1
                if child_owned:
                    child_copies[(scope[1], str(record["external_id"]))] = True
            if child_owned:
                graph_changed = _replace_child_owned_subagents(
                    session, snapshot, child_copies
                )
            else:
                inferred_authoritative_scopes = initial_subagent_scopes | (
                    richer_subagent_scopes - stale_subagent_scopes
                )
                authoritative_scopes = (
                    inferred_authoritative_scopes
                    if authoritative_subagent_scopes is None
                    else authoritative_subagent_scopes
                )
                graph_changed = False
                for provider, source_machine in authoritative_scopes:
                    scope_filter = (
                        Subagent.provider == provider,
                        Subagent.source_machine == source_machine,
                    )
                    if session.scalar(select(1).where(*scope_filter).limit(1)):
                        deleted = session.connection().execute(
                            delete(Subagent).where(*scope_filter)
                        )
                        graph_changed |= deleted.rowcount > 0
                for subagent in snapshot.subagents:
                    scope = (snapshot.provider, str(subagent["source_machine"]))
                    if scope in authoritative_scopes:
                        session.add(Subagent(**subagent))
                        graph_changed = True
            if snapshot.git_commits:
                merge_git_commits(session, snapshot.git_commits)
            if not (
                record_unchanged
                or idempotency_key is not None
                or written
                or repaired_metadata
                or graph_changed
            ):
                return IngestionResult(None, len(snapshot.conversations), 0, skipped)
            session.add_all(
                SubagentScope(provider=provider, source_machine=machine, lock_version=0)
                for provider, machine in sorted(initial_subagent_scopes)
            )
            session.add(
                IngestionRun(
                    id=run_id,
                    provider=snapshot.provider,
                    ingested_at=canonical_timestamp(datetime.now(UTC)),
                    conversations_received=len(snapshot.conversations),
                    conversations_written=written,
                    conversations_skipped=skipped,
                    malformed_records=snapshot.malformed_records,
                    duplicate_conversations=snapshot.duplicate_conversations,
                )
            )
            if idempotency_key is not None:
                session.add(
                    SyncReceipt(
                        idempotency_key=idempotency_key,
                        ingestion_run_id=run_id,
                    )
                )
    except IntegrityError as error:
        if idempotency_key is not None and (
            previous := _replayed_ingestion(engine, idempotency_key)
        ):
            return previous
        if (
            getattr(error.orig, "sqlstate", None) == "23505"
            and getattr(getattr(error.orig, "diag", None), "table_name", None)
            == Conversation.__tablename__
        ):
            # A conversation ID collision can still race the first read on
            # PostgreSQL. Its primary key is the table's sole unique constraint.
            raise SnapshotValidationError() from None
        raise
    return IngestionResult(run_id, len(snapshot.conversations), written, skipped)


_GIT_MERGE_CHUNK = 500


def merge_git_commits(session: Session, commits: list[dict[str, Any]]) -> None:
    """Merge commit counters with an order-independent join (ADR 0014).

    A commit seen from several clones, machines, or uploads converges on one row:
    counters keep their maximum, the time its earliest hour, and the identity the
    smallest non-null value under binary ordering. Repeating or reordering merges
    never changes the result.
    """
    postgresql = session.get_bind().dialect.name == "postgresql"
    if postgresql:
        from sqlalchemy.dialects.postgresql import insert as dialect_insert

        larger: Any = func.greatest
    else:
        from sqlalchemy.dialects.sqlite import insert as dialect_insert

        larger = func.max

    def binary(column: Any) -> Any:
        # PostgreSQL text comparison follows the database collation otherwise.
        return column.collate("C") if postgresql else column

    def smaller_text(current: Any, incoming: Any) -> Any:
        return case(
            (current.is_(None), incoming),
            (incoming.is_(None), current),
            (binary(incoming) < binary(current), incoming),
            else_=current,
        )

    table = cast(Table, GitCommit.__table__)
    # A stable key order keeps concurrent PostgreSQL upserts from deadlocking.
    ordered = sorted(commits, key=lambda item: (item["project"], item["fingerprint"]))
    for start in range(0, len(ordered), _GIT_MERGE_CHUNK):
        rows = [
            {
                "project": commit["project"],
                "fingerprint": commit["fingerprint"],
                "committed_at": commit["committed_at"],
                "additions": commit["additions"],
                "deletions": commit["deletions"],
                "files_changed": commit["files_changed"],
                "author_identity": commit.get("author_identity"),
            }
            for commit in ordered[start : start + _GIT_MERGE_CHUNK]
        ]
        statement = dialect_insert(table)
        excluded = statement.excluded
        current = table.c
        statement = statement.on_conflict_do_update(
            index_elements=[current.project, current.fingerprint],
            set_={
                "committed_at": smaller_text(
                    current.committed_at, excluded.committed_at
                ),
                "additions": larger(current.additions, excluded.additions),
                "deletions": larger(current.deletions, excluded.deletions),
                "files_changed": larger(current.files_changed, excluded.files_changed),
                "author_identity": smaller_text(
                    current.author_identity, excluded.author_identity
                ),
            },
        )
        session.execute(statement, rows)


def _add_rate_limits(
    session: Session, conversation_id: str, samples: list[dict[str, Any]]
) -> None:
    session.add_all(
        RateLimitSample(**{**sample, "conversation_id": conversation_id})
        for sample in samples
    )


def _fill_missing_dedup_keys(
    session: Session, conversation_id: str, calls: list[dict[str, Any]]
) -> bool:
    """Set null keys of stored calls from an identical copy, never changing a key.

    Equal conversation ranks can still yield different calls,
    for example when Claude Code sidechain replays are filtered only once the parent
    session is collected. Keys are therefore filled only when every stored call
    matches the incoming call with the same ID on every normalized column.
    """
    if not any(call.get("dedup_key") is not None for call in calls):
        return False
    columns = [
        column
        for column in ModelCall.__table__.columns
        if column.name not in {"conversation_id", "dedup_key"}
    ]
    stored = session.execute(
        select(ModelCall.dedup_key, *columns).where(
            ModelCall.conversation_id == conversation_id
        )
    ).all()
    incoming = {
        str(call["id"]): tuple(call.get(column.name) for column in columns)
        for call in calls
    }
    if len(stored) != len(incoming) or any(
        incoming.get(row.id) != tuple(row[1:]) for row in stored
    ):
        return False
    keys = {str(call["id"]): call.get("dedup_key") for call in calls}
    changed = False
    for row in stored:
        key = keys[row.id]
        if row.dedup_key is None and key is not None:
            session.execute(
                update(ModelCall)
                .where(ModelCall.id == row.id, ModelCall.dedup_key.is_(None))
                .values(dedup_key=key)
            )
            changed = True
    return changed


def _reconcile_tool_outcomes(
    session: Session, conversation_id: str, calls: list[dict[str, Any]]
) -> bool:
    if not any(call.get("outcome_source") is not None for call in calls):
        return False
    columns = ("id", "turn_id", "sequence", "timestamp", "tool_name", "outer_tool_name")
    incoming = {tuple(call[key] for key in columns): call for call in calls}
    stored = {
        tuple(getattr(row, key) for key in columns): row
        for row in session.scalars(
            select(ToolCall).where(ToolCall.conversation_id == conversation_id)
        )
    }
    if incoming.keys() != stored.keys():
        return False
    changed = False
    for key, row in stored.items():
        call = incoming[key]
        previous = (row.outcome, row.outcome_source)
        merged = merge_tool_outcome(previous, (call["outcome"], call["outcome_source"]))
        if merged != previous:
            row.outcome, row.outcome_source = merged
            changed = True
    return changed


def _subagents_owned_by_child(provider: str) -> bool:
    """Return whether a provider's relationships follow their child conversation."""
    from cli_consumption.adapters.registry import resolve_adapter_spec

    spec = resolve_adapter_spec(provider)
    return spec is not None and spec.subagent_ownership == "child"


def _latest_turn_counts_for(
    conversation_id: str | InstrumentedAttribute[str],
) -> Select[tuple[int, int]]:
    return (
        select(
            func.count().filter(Turn.status.in_(TERMINAL_TURN_STATES)),
            func.count(Turn.ended_at),
        )
        .where(Turn.conversation_id == conversation_id)
        .group_by(Turn.started_at)
        .order_by(Turn.started_at.desc().nulls_last())
        .limit(1)
    )


def _stored_child(
    session: Session, provider: str, external_id: str
) -> Conversation | None:
    """Find the stored owner even if older snapshots used a different row ID."""
    latest_turn_counts = _latest_turn_counts_for(Conversation.id)
    return session.scalar(
        select(Conversation)
        .where(
            Conversation.provider == provider,
            Conversation.external_id == external_id,
        )
        .order_by(
            *(
                getattr(Conversation, field).desc().nulls_last()
                for field in COPY_EVIDENCE_FIELDS
            ),
            *(
                func.coalesce(
                    latest_turn_counts.with_only_columns(count).scalar_subquery(), 0
                ).desc()
                for count in latest_turn_counts.selected_columns
            ),
            Conversation.content_hash.desc(),
            Conversation.id,
        )
        .limit(1)
        .with_for_update()
    )


def _chunks(values: list[str]) -> Iterator[list[str]]:
    for start in range(0, len(values), _ID_CHUNK):
        yield values[start : start + _ID_CHUNK]


def _replace_child_owned_subagents(
    session: Session,
    snapshot: Snapshot,
    child_copies: dict[tuple[str, str], bool],
) -> bool:
    """Make each relationship follow the stored copy of its child conversation.

    A written child replaces every relationship recorded for any previous copy of
    it, from any source machine, with the snapshot's relationships for that copy,
    which may be none. A child with exactly the stored rank from the stored source
    machine only fills a missing relationship. Relationships of children that are
    absent from the snapshot, or whose copy is stale, are left untouched.
    """
    written_children = sorted(
        {child for (_, child), written in child_copies.items() if written}
    )
    for chunk in _chunks(written_children):
        session.execute(
            delete(Subagent).where(
                Subagent.provider == snapshot.provider,
                Subagent.child_thread_id.in_(chunk),
            )
        )
    unchanged_children = sorted(
        {
            str(edge["child_thread_id"])
            for edge in snapshot.subagents
            if child_copies.get(
                (str(edge["source_machine"]), str(edge["child_thread_id"]))
            )
            is False
        }
    )
    related_children: set[str] = set()
    for chunk in _chunks(unchanged_children):
        related_children.update(
            session.scalars(
                select(Subagent.child_thread_id).where(
                    Subagent.provider == snapshot.provider,
                    Subagent.child_thread_id.in_(chunk),
                )
            )
        )
    added = False
    for subagent in snapshot.subagents:
        child = str(subagent["child_thread_id"])
        written = child_copies.get((str(subagent["source_machine"]), child))
        if written is None or (not written and child in related_children):
            continue
        session.add(Subagent(**subagent))
        added = True
    return added or bool(written_children)


def _canonical_idempotency_key(value: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, ValueError):
        raise ValueError("Idempotency key must be a canonical UUIDv4") from None
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError("Idempotency key must be a canonical UUIDv4")
    return value


def _replayed_ingestion(engine: Engine, idempotency_key: str) -> IngestionResult | None:
    with Session(engine) as session:
        run = session.scalar(
            select(IngestionRun)
            .join(SyncReceipt, SyncReceipt.ingestion_run_id == IngestionRun.id)
            .where(SyncReceipt.idempotency_key == idempotency_key)
        )
        if run is None:
            return None
        return IngestionResult(
            run.id,
            run.conversations_received,
            run.conversations_written,
            run.conversations_skipped,
        )


def validate_snapshot(snapshot: Snapshot) -> Snapshot:
    """Validate values and referential integrity before opening a transaction."""
    try:
        payload = SnapshotPayload.model_validate(snapshot.to_dict())
    except Exception as error:
        raise SnapshotValidationError() from error
    return validate_snapshot_payload(payload)


def validate_snapshot_payload(payload: SnapshotPayload) -> Snapshot:
    """Validate relationships in a snapshot whose fields are already validated."""
    from cli_consumption.adapters.registry import resolve_adapter_spec

    if resolve_adapter_spec(payload.provider) is None:
        raise SnapshotValidationError()

    groups = (
        payload.conversations,
        payload.turns,
        payload.model_calls,
        payload.tool_calls,
        payload.work_items,
        payload.context_samples,
        payload.turn_settings,
        payload.compaction_events,
        payload.subagents,
    )
    for records in groups:
        identifiers = [record.id for record in records]
        if len(identifiers) != len(set(identifiers)):
            raise SnapshotValidationError()

    conversation_ids = {record.id for record in payload.conversations}
    turns = {record.id: record.conversation_id for record in payload.turns}
    if any(record.provider != payload.provider for record in payload.conversations):
        raise SnapshotValidationError()
    if any(record.provider != payload.provider for record in payload.subagents):
        raise SnapshotValidationError()
    if any(record.conversation_id not in conversation_ids for record in payload.turns):
        raise SnapshotValidationError()

    child_groups = (
        payload.model_calls,
        payload.tool_calls,
        payload.work_items,
        payload.context_samples,
        payload.turn_settings,
        payload.compaction_events,
    )
    for records in child_groups:
        sequences: set[tuple[str, int]] = set()
        for record in records:
            if record.conversation_id not in conversation_ids:
                raise SnapshotValidationError()
            turn_id = record.turn_id
            if turn_id is not None and turns.get(turn_id) != record.conversation_id:
                raise SnapshotValidationError()
            sequence = getattr(record, "sequence", None)
            if sequence is not None:
                key = (record.conversation_id, sequence)
                if key in sequences:
                    raise SnapshotValidationError()
                sequences.add(key)

    sample_positions = {
        (sample.conversation_id, sample.sequence)
        for sample in payload.rate_limit_samples
    }
    if len(sample_positions) != len(payload.rate_limit_samples) or any(
        owner not in conversation_ids for owner, _ in sample_positions
    ):
        raise SnapshotValidationError()

    for conversation in payload.conversations:
        if len(conversation.models) != len(set(conversation.models)):
            raise SnapshotValidationError()
        _validate_time_range(conversation.started_at, conversation.ended_at)
    for turn in payload.turns:
        _validate_time_range(turn.started_at, turn.ended_at)
    for item in payload.work_items:
        if (
            item.started_at_ms is not None
            and item.completed_at_ms is not None
            and item.completed_at_ms < item.started_at_ms
        ):
            raise SnapshotValidationError()
    return Snapshot(**payload.model_dump())


def _validate_time_range(started_at: str | None, ended_at: str | None) -> None:
    if started_at is None or ended_at is None:
        return
    start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    end = datetime.fromisoformat(ended_at.replace("Z", "+00:00"))
    if end < start:
        raise SnapshotValidationError()


def _group(
    rows: list[dict[str, Any]], *, key: str = "conversation_id"
) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        result.setdefault(str(row[key]), []).append(row)
    return result


def _conversation_from_record(record: dict[str, Any]) -> Conversation:
    values = dict(record)
    values["models_json"] = json.dumps(values.pop("models"), separators=(",", ":"))
    return Conversation(**values)
