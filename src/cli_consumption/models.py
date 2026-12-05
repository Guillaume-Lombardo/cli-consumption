from __future__ import annotations

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal, SupportsIndex

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from cli_consumption.timestamps import canonical_timestamp

CURRENT_SNAPSHOT_SCHEMA = 8
MIN_SUPPORTED_SNAPSHOT_SCHEMA = 1
# Snapshot schema 2 adds this optional model-call counter; schema 1 must omit it.
CACHE_WRITE_1H_FIELD = "cache_write_1h_input_tokens"
# Snapshot schema 3 adds the replicated-call key (ADR 0010); older schemas omit it.
DEDUP_KEY_FIELD = "dedup_key"
# Fields each snapshot schema introduced on model calls, by introducing version.
_MODEL_CALL_FIELDS_BY_SCHEMA = {2: CACHE_WRITE_1H_FIELD, 3: DEDUP_KEY_FIELD}
# Snapshot schema 4 adds the conversation normalization version.
NORMALIZATION_VERSION_SCHEMA = 4
# Snapshot schema 5 adds the top-level partial-batch marker (ADR 0012).
PARTIAL_SNAPSHOT_SCHEMA = 5
RATE_LIMIT_SAMPLE_SCHEMA = 6
MAX_RATE_LIMIT_WINDOW_MINUTES = 366 * 24 * 60
# Snapshot schema 7 adds optional per-commit git activity counters (ADR 0014).
GIT_ACTIVITY_SCHEMA = 7
TOOL_OUTCOME_SCHEMA = 8
ToolOutcome = Literal["completed", "failed", "unknown"]
ToolOutcomeSource = Literal[
    "sqlite-v1",
    "sqlite-v2-inline",
    "sqlite-v2-part",
    "sqlite-v2-both",
    "sqlite-step-status",
]
MAX_GIT_LINES = 1_000_000_000
MAX_GIT_FILES = 10_000_000
GIT_FINGERPRINT_PATTERN = r"^[0-9a-f]{32}$"
GIT_AUTHOR_PATTERN = r"^(hmac-sha256:[0-9a-f]{64}|raw:[!-?A-~]{1,256}@[!-?A-~]{1,63})$"
MAX_SNAPSHOT_RECORDS = 250_000
MAX_SNAPSHOT_CONVERSATIONS = 10_000
MAX_MODELS_PER_CONVERSATION = 256
MAX_BIGINT = 9_223_372_036_854_775_807
MAX_INTEGER = 2_147_483_647

TOKEN_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)

NonNegativeBigInt = Annotated[StrictInt, Field(ge=0, le=MAX_BIGINT)]
PositiveBigInt = Annotated[StrictInt, Field(gt=0, le=MAX_BIGINT)]
NonNegativeInt = Annotated[StrictInt, Field(ge=0, le=MAX_INTEGER)]
Identifier64 = Annotated[StrictStr, Field(min_length=1, max_length=64)]
Identifier255 = Annotated[StrictStr, Field(min_length=1, max_length=255)]
Identifier512 = Annotated[StrictStr, Field(min_length=1, max_length=512)]
Identifier1024 = Annotated[StrictStr, Field(min_length=1, max_length=1024)]
Sha256Hex = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
Normalized64 = Annotated[
    StrictStr,
    Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/+-]*$"),
]
Normalized255 = Annotated[
    StrictStr,
    Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/+-]*$"),
]
Normalized512 = Annotated[
    StrictStr,
    Field(min_length=1, max_length=512, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/+-]*$"),
]


def _timestamp(value: str) -> str:
    return canonical_timestamp(value)


Timestamp = Annotated[
    StrictStr, Field(min_length=1, max_length=64), AfterValidator(_timestamp)
]


class SnapshotValidationError(ValueError):
    """A validation failure whose text is safe to expose locally or over HTTP."""

    def __init__(self, code: str = "invalid_snapshot") -> None:
        self.code = code
        super().__init__(code)


class StrictRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @field_validator("*", mode="after")
    @classmethod
    def reject_control_characters(cls, value: object) -> object:
        if isinstance(value, str) and any(ord(character) < 32 for character in value):
            raise ValueError("invalid text")
        return value


class TokenRecord(StrictRecord):
    input_tokens: NonNegativeBigInt
    cached_input_tokens: NonNegativeBigInt
    cache_write_input_tokens: NonNegativeBigInt
    uncached_input_tokens: NonNegativeBigInt
    output_tokens: NonNegativeBigInt
    reasoning_output_tokens: NonNegativeBigInt
    visible_output_tokens: NonNegativeBigInt
    unattributed_tokens: NonNegativeBigInt
    total_tokens: NonNegativeBigInt

    @model_validator(mode="after")
    def validate_token_composition(self) -> TokenRecord:
        if self.input_tokens != (
            self.cached_input_tokens
            + self.cache_write_input_tokens
            + self.uncached_input_tokens
        ):
            raise ValueError("invalid token composition")
        if self.output_tokens != (
            self.reasoning_output_tokens + self.visible_output_tokens
        ):
            raise ValueError("invalid token composition")
        if self.total_tokens != (
            self.input_tokens + self.output_tokens + self.unattributed_tokens
        ):
            raise ValueError("invalid token composition")
        return self


class ConversationRecord(TokenRecord):
    id: Identifier512
    provider: Normalized64
    external_id: Normalized512
    source_machine: Identifier255
    project: Identifier512
    project_source: Literal["git", "mapping", "none", "unmapped"]
    started_at: Timestamp | None
    ended_at: Timestamp | None
    duration_seconds: Annotated[StrictFloat, Field(ge=0, allow_inf_nan=False)] | None
    source: Normalized255
    models: Annotated[
        list[Normalized255], Field(max_length=MAX_MODELS_PER_CONVERSATION)
    ]
    iterations: NonNegativeInt
    model_calls: NonNegativeInt
    tool_calls: NonNegativeInt
    compactions: NonNegativeInt
    event_count: NonNegativeInt
    content_hash: Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
    normalization_version: Annotated[StrictInt, Field(gt=0, le=MAX_INTEGER)] | None = (
        None
    )


class TurnRecord(TokenRecord):
    id: Identifier1024
    conversation_id: Identifier512
    external_id: Normalized512
    started_at: Timestamp | None
    ended_at: Timestamp | None
    status: Literal["aborted", "completed", "in-progress"]
    duration_ms: NonNegativeBigInt | None
    time_to_first_token_ms: NonNegativeBigInt | None
    model_calls: NonNegativeInt
    tool_calls: NonNegativeInt


class ModelCallRecord(TokenRecord):
    id: Identifier1024
    conversation_id: Identifier512
    turn_id: Identifier1024 | None
    sequence: NonNegativeInt
    timestamp: Timestamp | None
    model: Normalized255
    # Subset of cache_write_input_tokens written with a one-hour cache lifetime.
    # Null means the provider did not report a cache-write duration breakdown; the
    # remainder of cache_write_input_tokens is never presented as a measured split.
    cache_write_1h_input_tokens: NonNegativeBigInt | None = None
    # SHA-256 digest of the provider's response and request identifiers (ADR 0010).
    # Copies of one provider response share it; null means the provider cannot
    # replicate a response or did not identify it, so the call is always counted.
    dedup_key: Sha256Hex | None = None

    @model_validator(mode="after")
    def validate_cache_write_split(self) -> ModelCallRecord:
        if (
            self.cache_write_1h_input_tokens is not None
            and self.cache_write_1h_input_tokens > self.cache_write_input_tokens
        ):
            raise ValueError("invalid token composition")
        return self


class ToolCallRecord(StrictRecord):
    id: Identifier1024
    conversation_id: Identifier512
    turn_id: Identifier1024 | None
    sequence: NonNegativeInt
    timestamp: Timestamp | None
    tool_name: Normalized512
    outer_tool_name: Normalized512
    outcome: ToolOutcome | None = None
    outcome_source: ToolOutcomeSource | None = None

    @model_validator(mode="after")
    def validate_outcome_source(self) -> ToolCallRecord:
        if self.outcome is not None and self.outcome_source in (None, "sqlite-v1"):
            raise ValueError("tool outcome requires a qualified source")
        return self


def merge_tool_outcome(
    left: tuple[str | None, str | None], right: tuple[str | None, str | None]
) -> tuple[str | None, str | None]:
    """Combine equivalent copies of a call. Conflicting evidence stays unknown."""
    if left[0] is None and right[0] is not None:
        return right
    if right[0] is None and left[0] is not None:
        return left
    source = max(
        (left[1], right[1]),
        key=lambda value: (value == "sqlite-v2-both", value or ""),
    )
    return (left[0] if left[0] == right[0] else "unknown", source)


class WorkItemRecord(StrictRecord):
    id: Identifier1024
    conversation_id: Identifier512
    turn_id: Identifier1024 | None
    sequence: NonNegativeInt
    kind: Literal[
        "agent-coordination",
        "command",
        "compaction",
        "dynamic-tool",
        "extension",
        "file-change",
        "mcp-tool",
        "media",
        "message",
        "other",
        "reasoning",
        "subagent-activity",
        "user-message",
    ]
    tool_name: Normalized512 | None
    started_at_ms: NonNegativeBigInt | None
    completed_at_ms: NonNegativeBigInt | None
    duration_ms: NonNegativeBigInt | None
    status: Literal["completed", "failed", "in-progress", "unknown"]


class ContextSampleRecord(StrictRecord):
    id: Identifier1024
    conversation_id: Identifier512
    turn_id: Identifier1024 | None
    sequence: NonNegativeInt
    timestamp: Timestamp | None
    input_tokens: NonNegativeBigInt
    context_window_tokens: PositiveBigInt


class TurnSettingRecord(StrictRecord):
    id: Identifier1024
    conversation_id: Identifier512
    turn_id: Identifier1024
    model: Normalized255 | None
    effort: Normalized64 | None
    collaboration_mode: Normalized64 | None
    service_tier: Normalized64 | None
    context_window_tokens: PositiveBigInt | None


class CompactionEventRecord(StrictRecord):
    id: Identifier1024
    conversation_id: Identifier512
    turn_id: Identifier1024 | None
    sequence: NonNegativeInt
    timestamp: Timestamp | None


class RateLimitSampleRecord(StrictRecord):
    conversation_id: Identifier512
    sequence: Annotated[StrictInt, Field(gt=0, le=MAX_SNAPSHOT_RECORDS)]
    window: Literal["primary", "secondary"]
    window_minutes: Annotated[StrictInt, Field(gt=0, le=MAX_RATE_LIMIT_WINDOW_MINUTES)]
    used_percent: Annotated[StrictFloat, Field(ge=0, le=100, allow_inf_nan=False)]
    timestamp: Timestamp
    resets_at: Timestamp
    rate_limit_reached_type: Literal["rate-limit", "credits", "usage-limit"] | None
    spend_control_reached: StrictBool | None

    @model_validator(mode="after")
    def validate_window(self) -> RateLimitSampleRecord:
        reset = datetime.fromisoformat(self.resets_at)
        try:
            start = reset - timedelta(minutes=self.window_minutes)
        except OverflowError:
            raise ValueError("invalid rate limit window") from None
        if not start <= datetime.fromisoformat(self.timestamp) <= reset:
            raise ValueError("invalid rate limit window")
        return self


class GitCommitRecord(StrictRecord):
    """Content-free counters of one commit, keyed by project and fingerprint."""

    project: Identifier512
    fingerprint: Annotated[StrictStr, Field(pattern=GIT_FINGERPRINT_PATTERN)]
    committed_at: Timestamp
    additions: Annotated[StrictInt, Field(ge=0, le=MAX_GIT_LINES)]
    deletions: Annotated[StrictInt, Field(ge=0, le=MAX_GIT_LINES)]
    files_changed: Annotated[StrictInt, Field(ge=0, le=MAX_GIT_FILES)]
    author_identity: (
        Annotated[StrictStr, Field(max_length=332, pattern=GIT_AUTHOR_PATTERN)] | None
    ) = None

    @model_validator(mode="after")
    def validate_hour(self) -> GitCommitRecord:
        # Commit times are coarsened to the UTC hour before they leave the machine.
        instant = datetime.fromisoformat(self.committed_at)
        if instant.minute or instant.second or instant.microsecond:
            raise ValueError("commit time must be an hour")
        return self


class SubagentRecord(StrictRecord):
    id: Identifier1024
    provider: Normalized64
    source_machine: Identifier255
    parent_thread_id: Normalized512
    child_thread_id: Normalized512
    status: Literal["aborted", "completed", "failed", "in-progress", "unknown"]
    created_at_ms: NonNegativeBigInt | None
    updated_at_ms: NonNegativeBigInt | None
    agent_role: Literal[
        "other", "planning", "research", "review", "test", "unspecified", "worker"
    ]
    tokens_used: NonNegativeBigInt | None


class SnapshotPayload(StrictRecord):
    # An absent version is a legacy schema-1 payload.
    schema_version: Literal[1, 2, 3, 4, 5, 6, 7, 8] = 1
    provider: Normalized64
    conversations: Annotated[
        list[ConversationRecord], Field(max_length=MAX_SNAPSHOT_CONVERSATIONS)
    ] = Field(default_factory=list)
    turns: list[TurnRecord] = Field(default_factory=list)
    model_calls: list[ModelCallRecord] = Field(default_factory=list)
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    work_items: list[WorkItemRecord] = Field(default_factory=list)
    context_samples: list[ContextSampleRecord] = Field(default_factory=list)
    turn_settings: list[TurnSettingRecord] = Field(default_factory=list)
    compaction_events: list[CompactionEventRecord] = Field(default_factory=list)
    rate_limit_samples: list[RateLimitSampleRecord] = Field(default_factory=list)
    subagents: list[SubagentRecord] = Field(default_factory=list)
    # Provider-neutral git counters; they travel only in partial snapshots.
    git_commits: list[GitCommitRecord] = Field(default_factory=list)
    malformed_records: NonNegativeInt = 0
    duplicate_conversations: NonNegativeInt = 0
    # One bounded batch of a larger collection: it never replaces a scope-owned
    # subagent graph (ADR 0012).
    partial: StrictBool = False

    @field_validator(
        "conversations",
        "turns",
        "model_calls",
        "tool_calls",
        "work_items",
        "context_samples",
        "turn_settings",
        "compaction_events",
        "rate_limit_samples",
        "subagents",
        "git_commits",
    )
    @classmethod
    def bound_collection(cls, value: list[object]) -> list[object]:
        if len(value) > MAX_SNAPSHOT_RECORDS:
            raise ValueError("too many records")
        return value

    @model_validator(mode="after")
    def bound_total_records(self) -> SnapshotPayload:
        total = sum(
            len(records)
            for records in (
                self.conversations,
                self.turns,
                self.model_calls,
                self.tool_calls,
                self.work_items,
                self.context_samples,
                self.turn_settings,
                self.compaction_events,
                self.rate_limit_samples,
                self.subagents,
                self.git_commits,
            )
        )
        if total > MAX_SNAPSHOT_RECORDS:
            raise ValueError("too many records")
        return self

    @model_validator(mode="after")
    def validate_git_commits(self) -> SnapshotPayload:
        # Git counters are provider-neutral: they travel only in partial snapshots,
        # which never replace a scope-owned graph, and each commit appears once.
        if self.git_commits:
            keys = {(commit.project, commit.fingerprint) for commit in self.git_commits}
            if not self.partial or len(keys) != len(self.git_commits):
                raise ValueError("invalid git commits")
        return self

    @model_validator(mode="after")
    def validate_tool_outcome_provider(self) -> SnapshotPayload:
        for call in self.tool_calls:
            if call.outcome_source is not None:
                provider = (
                    "antigravity"
                    if call.outcome_source == "sqlite-step-status"
                    else "opencode"
                )
                if self.provider != provider:
                    raise ValueError(
                        "tool outcome source is unsupported for this provider"
                    )
        return self

    @model_validator(mode="after")
    def upgrade_legacy_schema(self) -> SnapshotPayload:
        """Keep older schemas strict, then represent them as the current schema.

        Legacy payloads must omit fields introduced by later schema versions.
        An absent normalization version means the adapter generation is unknown.
        """
        if self.schema_version < CURRENT_SNAPSHOT_SCHEMA:
            newer = {
                name
                for version, name in _MODEL_CALL_FIELDS_BY_SCHEMA.items()
                if version > self.schema_version
            }
            if any(newer & record.model_fields_set for record in self.model_calls):
                raise ValueError("field requires a newer snapshot schema")
            if self.schema_version < NORMALIZATION_VERSION_SCHEMA and any(
                "normalization_version" in record.model_fields_set
                for record in self.conversations
            ):
                raise ValueError("field requires a newer snapshot schema")
            if (
                self.schema_version < PARTIAL_SNAPSHOT_SCHEMA
                and "partial" in self.model_fields_set
            ):
                raise ValueError("field requires a newer snapshot schema")
            if (
                self.schema_version < RATE_LIMIT_SAMPLE_SCHEMA
                and "rate_limit_samples" in self.model_fields_set
            ):
                raise ValueError("field requires a newer snapshot schema")
            if (
                self.schema_version < GIT_ACTIVITY_SCHEMA
                and "git_commits" in self.model_fields_set
            ):
                raise ValueError("field requires a newer snapshot schema")
            if self.schema_version < TOOL_OUTCOME_SCHEMA and any(
                {"outcome", "outcome_source"} & record.model_fields_set
                for record in self.tool_calls
            ):
                raise ValueError("field requires a newer snapshot schema")
            self.schema_version = CURRENT_SNAPSHOT_SCHEMA
        return self


def empty_tokens() -> dict[str, int]:
    return {
        **dict.fromkeys(TOKEN_FIELDS, 0),
        "uncached_input_tokens": 0,
        "visible_output_tokens": 0,
        "unattributed_tokens": 0,
    }


@dataclass(slots=True)
class Snapshot:
    """Mutable provider-neutral records built by adapters."""

    provider: str
    conversations: list[dict[str, Any]] = field(default_factory=list)
    turns: list[dict[str, Any]] = field(default_factory=list)
    model_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    work_items: list[dict[str, Any]] = field(default_factory=list)
    context_samples: list[dict[str, Any]] = field(default_factory=list)
    turn_settings: list[dict[str, Any]] = field(default_factory=list)
    compaction_events: list[dict[str, Any]] = field(default_factory=list)
    rate_limit_samples: list[dict[str, Any]] = field(default_factory=list)
    subagents: list[dict[str, Any]] = field(default_factory=list)
    git_commits: list[dict[str, Any]] = field(default_factory=list)
    malformed_records: int = 0
    duplicate_conversations: int = 0
    schema_version: int = CURRENT_SNAPSHOT_SCHEMA
    partial: bool = False
    # Internal candidate capacity; never part of the normalized snapshot payload.
    _record_limit: int | None = field(default=None, repr=False, kw_only=True)

    def __post_init__(self) -> None:
        for name in _SNAPSHOT_COLLECTIONS:
            values = getattr(self, name)
            setattr(self, name, _SnapshotRecordList(self, values))
        if sum(len(getattr(self, name)) for name in _SNAPSHOT_COLLECTIONS) > (
            MAX_SNAPSHOT_RECORDS
        ):
            raise SnapshotValidationError("snapshot_too_large")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "provider": self.provider,
            **{
                name: [deepcopy(record) for record in getattr(self, name)]
                for name in _SNAPSHOT_COLLECTIONS
                if name not in _OPTIONAL_COLLECTIONS or getattr(self, name)
            },
            "malformed_records": self.malformed_records,
            "duplicate_conversations": self.duplicate_conversations,
            "schema_version": self.schema_version,
        }
        # Complete snapshots keep their established payload shape.
        if self.partial:
            payload["partial"] = True
        return payload

    def __deepcopy__(self, _memo: dict[int, object]) -> Snapshot:
        return Snapshot.from_dict(self.to_dict())

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> Snapshot:
        try:
            payload = SnapshotPayload.model_validate(value)
        except Exception as error:
            raise SnapshotValidationError() from error
        values = payload.model_dump()
        return cls(**values)


_SNAPSHOT_COLLECTIONS = (
    "conversations",
    "turns",
    "model_calls",
    "tool_calls",
    "work_items",
    "context_samples",
    "turn_settings",
    "compaction_events",
    "rate_limit_samples",
    "subagents",
    "git_commits",
)
# Collections emitted only when non-empty, keeping earlier payload shapes.
_OPTIONAL_COLLECTIONS = frozenset({"rate_limit_samples", "git_commits"})


class _SnapshotRecordList(list[dict[str, Any]]):
    def __init__(self, owner: Snapshot, values: list[dict[str, Any]]) -> None:
        self._owner = owner
        super().__init__(values)

    def _require_capacity(self, added: int) -> None:
        total = sum(len(getattr(self._owner, name)) for name in _SNAPSHOT_COLLECTIONS)
        limit = MAX_SNAPSHOT_RECORDS
        if self._owner._record_limit is not None:
            limit = min(limit, self._owner._record_limit)
        if total + added > limit:
            raise SnapshotValidationError("snapshot_too_large")

    def append(self, value: dict[str, Any]) -> None:
        self._require_capacity(1)
        super().append(value)

    def extend(self, values: Iterable[dict[str, Any]]) -> None:
        materialized = list(values)
        self._require_capacity(len(materialized))
        super().extend(materialized)

    def insert(self, index: SupportsIndex, value: dict[str, Any]) -> None:
        self._require_capacity(1)
        super().insert(index, value)

    def __iadd__(self, values: Iterable[dict[str, Any]]) -> _SnapshotRecordList:
        self.extend(values)
        return self
