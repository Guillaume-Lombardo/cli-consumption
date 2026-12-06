from __future__ import annotations

import os
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISDIR
from typing import Literal, get_args

from cli_consumption.adapters._incremental import (
    MAX_INCREMENTAL_BATCHES,
    is_batchable_limit,
)
from cli_consumption.adapters._shared import (
    ProviderDataLimitError,
    ProviderFileTypeError,
    ProviderSQLiteInvalidHeaderError,
    ProviderSQLiteSourceError,
    glob_provider_files,
)
from cli_consumption.adapters.aider import AiderAdapter
from cli_consumption.adapters.amazon_q import AmazonQAdapter
from cli_consumption.adapters.amp import AmpAdapter
from cli_consumption.adapters.antigravity import (
    AntigravityAdapter,
    has_antigravity_store,
)
from cli_consumption.adapters.base import (
    Adapter,
    IncrementalAdapter,
    UnsupportedProviderFormat,
)
from cli_consumption.adapters.claude import ClaudeAdapter
from cli_consumption.adapters.cline import ClineAdapter
from cli_consumption.adapters.codex import CodexAdapter
from cli_consumption.adapters.continue_cli import ContinueAdapter
from cli_consumption.adapters.copilot import CopilotAdapter
from cli_consumption.adapters.crush import CrushAdapter
from cli_consumption.adapters.cursor import CHAT_STORE_GLOB, CursorAdapter
from cli_consumption.adapters.gemini import GeminiAdapter
from cli_consumption.adapters.goose import GooseAdapter
from cli_consumption.adapters.grok import GrokAdapter
from cli_consumption.adapters.kilo import KiloAdapter
from cli_consumption.adapters.kimi import KimiAdapter
from cli_consumption.adapters.mistral_vibe import (
    MistralVibeAdapter,
    MistralVibeSessionRootAdapter,
)
from cli_consumption.adapters.opencode import (
    DATABASE_MARKERS as OPENCODE_DATABASE_MARKERS,
)
from cli_consumption.adapters.opencode import (
    OpenCodeAdapter,
    OpenCodeDatabaseAdapter,
    validate_database_override,
)
from cli_consumption.adapters.openhands import (
    OpenHandsAdapter,
    OpenHandsConversationDirectoryAdapter,
)
from cli_consumption.adapters.pi import (
    PI_SESSION_GLOB,
    PiAdapter,
    PiSessionDirectoryAdapter,
    has_pi_workspace_journal,
)
from cli_consumption.adapters.plandex import PlandexAdapter
from cli_consumption.adapters.qwen import QwenAdapter

SupportStatus = Literal["supported"]
TokenSemantics = Literal[
    "additive", "conversation-aggregate", "context-snapshot", "unavailable"
]
# Signals the normalized adapter output can distinguish from an unreported value.
UsageSignal = Literal[
    "cache", "compaction", "aborts", "workItems", "delegation", "toolOutcomes"
]
USAGE_SIGNALS: tuple[UsageSignal, ...] = get_args(UsageSignal)

# Who owns a stored subagent relationship (ADR 0011): its provider/source-machine
# graph ("scope", ADR 0003) or the stored copy of its child conversation ("child").
SubagentOwnership = Literal["scope", "child"]
CompatibilityStatus = Literal[
    "no-data",
    "detected",
    "compatible",
    "degraded",
    "oversized",
    "unsupported-schema",
]
DiagnosticIssue = Literal["inspection-failed", "malformed-records", "oversized-file"]


@dataclass(frozen=True, slots=True)
class AdapterQualification:
    """Auditable provenance for one synthetic provider-format contract."""

    version: str
    qualified_on: str
    format: str
    fixture: str
    provenance: str
    limitations: str


@dataclass(frozen=True, slots=True)
class HomeOverride:
    """An environment variable and its relative path to the adapter's source."""

    variable: str
    suffix: str = ""
    comma_separated: bool = False
    # Some session directory overrides change the layout passed to the reader.
    markers: tuple[str, ...] = ()
    adapter_type: type[Adapter] | None = None
    allow_relative: bool = False


@dataclass(frozen=True, slots=True)
class SourceHome:
    """One local store with environment overrides in decreasing precedence."""

    default: str
    overrides: tuple[HomeOverride, ...] = ()
    markers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AdapterSpec:
    """Static registration data for a provider adapter."""

    name: str
    adapter_type: type[Adapter]
    default_home: str
    markers: tuple[str, ...]
    aliases: tuple[str, ...] = ()
    support: SupportStatus = "supported"
    token_semantics: TokenSemantics = "unavailable"
    subagent_ownership: SubagentOwnership = "scope"
    # Exact presentation value for maintained docs; never emitted by diagnostics.
    documented_source: str = ""
    # Repository-only qualification metadata; never emitted by diagnostics.
    qualification: AdapterQualification | None = None
    home_overrides: tuple[HomeOverride, ...] = ()
    local_homes: tuple[SourceHome, ...] = ()
    # Increase when this adapter changes the normalization of existing sources.
    normalization_version: int = 1
    source_matcher: Callable[[Path], bool] | None = None
    usage_signals: tuple[UsageSignal, ...] = ()


@dataclass(frozen=True, slots=True)
class ProviderDiagnostic:
    """Privacy-minimized result of checking one local provider store."""

    name: str
    aliases: tuple[str, ...]
    support: SupportStatus
    status: CompatibilityStatus
    token_semantics: TokenSemantics
    issues: tuple[DiagnosticIssue, ...] = ()
    home_unavailable: bool = False

    def to_dict(self) -> dict[str, str | list[str]]:
        result: dict[str, str | list[str]] = {
            "name": self.name,
            "aliases": list(self.aliases),
            "issues": list(self.issues),
            "support": self.support,
            "status": self.status,
            "token_semantics": self.token_semantics,
        }
        if self.home_unavailable:
            result["warning"] = PROVIDER_HOME_UNAVAILABLE
        return result


PROVIDER_HOME_UNAVAILABLE = "provider_home_unavailable"
_ANTIGRAVITY_HOME = HomeOverride("ANTIGRAVITY_HOME")
_CLAUDE_HOME = HomeOverride("CLAUDE_CONFIG_DIR", comma_separated=True)
_OPENCODE_HOME = HomeOverride("XDG_DATA_HOME", "opencode")
_QUALIFIED_ON = "2026-12-03"


def _qualification(
    name: str,
    version: str,
    format: str,
    provenance: str,
    limitations: str,
    *,
    qualified_on: str = _QUALIFIED_ON,
) -> AdapterQualification:
    return AdapterQualification(
        version=version,
        qualified_on=qualified_on,
        format=format,
        fixture=f"tests/test_{name.replace('-', '_')}_adapter.py",
        provenance=provenance,
        limitations=limitations,
    )


ADAPTER_SPECS = (
    AdapterSpec(
        "aider",
        AiderAdapter,
        ".aider",
        ("analytics.jsonl",),
        documented_source="~/.aider/analytics.jsonl",
        token_semantics="additive",
        usage_signals=("aborts",),
        qualification=_qualification(
            "aider",
            "analytics schema (unversioned)",
            "analytics JSONL",
            "https://github.com/Aider-AI/aider/tree/5dc9490bb35f9729ef2c95d00a19ccd30c26339c",
            "Opt-in analytics; no projects, tools, cache, reasoning, or durations.",
        ),
    ),
    AdapterSpec(
        "amazon-q",
        AmazonQAdapter,
        ".local/share/amazon-q",
        ("data.sqlite3",),
        documented_source="~/.local/share/amazon-q/data.sqlite3",
        home_overrides=(
            HomeOverride("Q_CLI_DATA_DIR"),
            *(
                (HomeOverride("XDG_DATA_HOME", "amazon-q"),)
                if sys.platform.startswith("linux")
                else ()
            ),
        ),
        qualification=_qualification(
            "amazon-q",
            "CLI 1.19.7 / conversation state (unversioned)",
            "SQLite conversations and serialized state",
            "https://github.com/aws/amazon-q-developer-cli/tree/15cc8f3cd18c4272925ce1c7053268eedff1ea0a",
            "Persistent conversations only; token counters unavailable; successor Kiro "
            "CLI not read.",
        ),
    ),
    AdapterSpec(
        "amp",
        AmpAdapter,
        ".local/share/amp",
        ("threads",),
        documented_source="~/.local/share/amp/threads/",
        home_overrides=(
            (HomeOverride("XDG_DATA_HOME", "amp"),)
            if sys.platform not in {"darwin", "win32"}
            else ()
        ),
        token_semantics="additive",
        usage_signals=("cache", "aborts"),
        qualification=_qualification(
            "amp",
            "thread mirror (unversioned)",
            "thread JSON",
            "https://web.archive.org/web/20260825165815id_/https://ampcode.com/manual",
            "No subthreads, compactions, reasoning split, or latency.",
        ),
    ),
    AdapterSpec(
        "antigravity",
        AntigravityAdapter,
        ".t3/userdata/providers/antigravity",
        ("*/antigravity-acp/conversations/*.db", "conversations/*.db"),
        documented_source=(
            "~/.t3/userdata/providers/antigravity/*/antigravity-acp/ and "
            "~/.gemini/antigravity-cli/"
        ),
        local_homes=(
            SourceHome(".t3/userdata/providers/antigravity", (_ANTIGRAVITY_HOME,)),
            SourceHome(".gemini/antigravity-cli", (_ANTIGRAVITY_HOME,)),
        ),
        source_matcher=has_antigravity_store,
        token_semantics="additive",
        usage_signals=("cache", "toolOutcomes"),
        qualification=_qualification(
            "antigravity",
            "ACP 1.5.17",
            "SQLite trajectories with protobuf metadata",
            "https://antigravity.google/docs/ide/extensions/acp/",
            "Local cascade conversations only; standalone layout unverified; "
            "no fork lineage or retries.",
            qualified_on="2026-12-05",
        ),
    ),
    AdapterSpec(
        "codex",
        CodexAdapter,
        ".codex",
        ("sessions",),
        documented_source="~/.codex/sessions/",
        home_overrides=(HomeOverride("CODEX_HOME"),),
        token_semantics="additive",
        usage_signals=("cache", "compaction", "aborts", "workItems", "delegation"),
        qualification=_qualification(
            "codex",
            "rollout schema (unversioned)",
            "active and archived session rollout JSONL, plain or Zstandard-compressed",
            "https://github.com/openai/codex/tree/2f761ae8210082c21cdd471131fa2118680a6059",
            "Local rollout metadata from plain JSONL or one "
            "dictionary-free Zstandard frame.",
        ),
        # 3: normalized rate limit observations (G1L-659).
        normalization_version=3,
    ),
    AdapterSpec(
        "copilot",
        CopilotAdapter,
        ".copilot",
        ("session-state",),
        documented_source="~/.copilot/session-state/",
        home_overrides=(HomeOverride("COPILOT_HOME"),),
        token_semantics="conversation-aggregate",
        usage_signals=("cache", "compaction"),
        qualification=_qualification(
            "copilot",
            "CLI 1.0.119 / event schema v1",
            "session event JSONL",
            "https://github.com/github/copilot-cli/tree/v1.0.119",
            "Shutdown aggregates only; no per-turn token attribution; bounded "
            "split-journal history.",
        ),
        # 2: restore linked journal history and exclude duplicate events (G1L-881).
        normalization_version=2,
    ),
    AdapterSpec(
        "continue",
        ContinueAdapter,
        ".continue",
        ("sessions",),
        documented_source="~/.continue/sessions/",
        home_overrides=(HomeOverride("CONTINUE_GLOBAL_DIR"),),
        token_semantics="additive",
        usage_signals=("cache", "compaction"),
        qualification=_qualification(
            "continue",
            "session schema (unversioned)",
            "session JSON",
            "https://github.com/continuedev/continue/tree/5522c6f44ca0ac3528b37244818fbfa39b5af470",
            "No reliable message timing, context windows, compaction timing, "
            "or latency.",
        ),
    ),
    AdapterSpec(
        "crush",
        CrushAdapter,
        ".local/share/crush",
        ("projects.json", "crush.db", ".crush/crush.db"),
        documented_source="~/.local/share/crush/",
        home_overrides=(
            HomeOverride("CRUSH_GLOBAL_DATA"),
            HomeOverride("XDG_DATA_HOME", "crush"),
        ),
        token_semantics="context-snapshot",
        usage_signals=("compaction", "aborts"),
        qualification=_qualification(
            "crush",
            "CLI 0.105.0",
            "project registry and additive SQLite migrations",
            "https://github.com/charmbracelet/crush/tree/v0.105.0",
            "Latest context snapshot only; no additive per-call usage.",
        ),
    ),
    AdapterSpec(
        "cursor",
        CursorAdapter,
        ".cursor",
        ("chats", "projects/*/agent-transcripts"),
        normalization_version=2,
        documented_source="~/.cursor/",
        local_homes=(
            SourceHome(
                ".cursor/chats",
                (
                    HomeOverride("CURSOR_CONFIG_DIR", "chats"),
                    HomeOverride("XDG_CONFIG_HOME", "cursor/chats"),
                ),
                (CHAT_STORE_GLOB,),
            ),
            SourceHome(
                ".cursor/projects",
                (HomeOverride("CURSOR_DATA_DIR", "projects"),),
                ("*/agent-transcripts",),
            ),
        ),
        qualification=_qualification(
            "cursor",
            "CLI 2026.12.02-8b70b6c",
            "transcript JSONL and chat SQLite",
            "https://web.archive.org/web/20260815113223id_/https://cursor.com/docs/cli/overview",
            "No per-message timing or tokens; model attribution is incomplete; "
            "subagent stores excluded.",
        ),
    ),
    AdapterSpec(
        "gemini",
        GeminiAdapter,
        ".gemini",
        ("tmp",),
        documented_source="~/.gemini/tmp/",
        home_overrides=(HomeOverride("GEMINI_CLI_HOME", ".gemini"),),
        token_semantics="additive",
        usage_signals=("cache", "aborts"),
        qualification=_qualification(
            "gemini",
            "session history (unversioned)",
            "active history JSON and JSONL",
            "https://github.com/google-gemini/gemini-cli/tree/6b254d01e029c1e5bef86cd321f8abdd762e577f",
            "Nested agents excluded; hashed projects are not reversed.",
        ),
    ),
    AdapterSpec(
        "goose",
        GooseAdapter,
        ".local/share/goose/sessions",
        ("sessions.db",),
        normalization_version=2,
        documented_source="~/.local/share/goose/sessions/sessions.db",
        home_overrides=(
            HomeOverride("GOOSE_PATH_ROOT", "data/sessions"),
            HomeOverride("XDG_DATA_HOME", "goose/sessions"),
        ),
        token_semantics="additive",
        usage_signals=("cache", "compaction", "aborts"),
        qualification=_qualification(
            "goose",
            "CLI 1.61.1 / schema v18",
            "SQLite sessions and usage ledger",
            "https://github.com/aaif-goose/goose/tree/v1.61.1",
            "Schemas v16-v18; no legacy JSONL, subagents, reasoning, or latency.",
        ),
    ),
    AdapterSpec(
        "grok",
        GrokAdapter,
        ".grok",
        ("sessions/*/*/summary.json",),
        normalization_version=2,
        documented_source="~/.grok/sessions/",
        home_overrides=(HomeOverride("GROK_HOME"),),
        token_semantics="additive",
        usage_signals=("cache", "compaction", "aborts"),
        qualification=_qualification(
            "grok",
            "session schema (unversioned)",
            "summary, updates, and events JSONL",
            "https://github.com/xai-org/grok-build/tree/2bdd1d6a6369de0e8c68132ea4539e9abd9e14a8",
            "No costs, subagent relationships, rewinds, or manual compactions.",
        ),
    ),
    AdapterSpec(
        "claude",
        ClaudeAdapter,
        ".config/claude",
        ("projects/*/*.jsonl",),
        documented_source="~/.config/claude/projects/ and ~/.claude/projects/",
        local_homes=(
            SourceHome(
                ".config/claude",
                (_CLAUDE_HOME, HomeOverride("XDG_CONFIG_HOME", "claude")),
            ),
            SourceHome(".claude", (_CLAUDE_HOME,)),
        ),
        aliases=("claude-code",),
        token_semantics="additive",
        subagent_ownership="child",
        usage_signals=("cache", "compaction", "aborts", "delegation"),
        qualification=_qualification(
            "claude",
            "transcript schema (unversioned), synthetic subagent and usage fixtures",
            "project session and subagent JSONL",
            "https://github.com/anthropics/claude-code/tree/82f1e0093d89ad6ab5f999f42b2f9c4d682ccd50",
            "Sessions, subagents, thinking, advisor iterations, and cache-write "
            "durations; no context windows, effort, or latency.",
        ),
    ),
    AdapterSpec(
        "cline",
        ClineAdapter,
        ".cline/data",
        ("sessions/sessions.db",),
        documented_source="~/.cline/data/sessions/sessions.db",
        home_overrides=(
            HomeOverride("CLINE_DATA_DIR"),
            HomeOverride("CLINE_DIR", "data"),
        ),
        token_semantics="additive",
        usage_signals=("cache",),
        qualification=_qualification(
            "cline",
            "SDK session schema (unversioned)",
            "SQLite session index and message JSON",
            "https://github.com/cline/cline/tree/2a0f0485807a95c181bf8077da5689101f8b3cb1",
            "No costs or arbitrary task metadata; imported sessions excluded; "
            "artifacts must remain present.",
        ),
    ),
    AdapterSpec(
        "kilo",
        KiloAdapter,
        ".local/share/kilo",
        ("kilo.db",),
        normalization_version=2,
        documented_source="~/.local/share/kilo/kilo.db",
        home_overrides=(HomeOverride("XDG_DATA_HOME", "kilo"),),
        token_semantics="additive",
        usage_signals=("cache", "compaction", "aborts"),
        qualification=_qualification(
            "kilo",
            "CLI 7.8.40",
            "SQLite session, message, and part tables",
            "https://github.com/Kilo-Org/kilocode/tree/v7.8.40",
            "CLI store only; no legacy IDE tasks, cloud sessions, or subagents.",
        ),
    ),
    AdapterSpec(
        "kimi",
        KimiAdapter,
        ".kimi",
        (
            "sessions/*/*/wire.jsonl",
            "sessions/*/session_*/state.json",
            "sessions/*/ses_*/state.json",
        ),
        documented_source="~/.kimi/sessions/ and ~/.kimi-code/sessions/",
        local_homes=(
            SourceHome(".kimi", (HomeOverride("KIMI_SHARE_DIR"),)),
            SourceHome(".kimi-code", (HomeOverride("KIMI_CODE_HOME"),)),
        ),
        token_semantics="additive",
        # Kimi Code agent relationships follow their child conversation copy, so
        # whole and batched collections store the same graph (ADR 0011, G1L-674).
        subagent_ownership="child",
        # 2: Kimi Code copy hashes include the mapped project (G1L-674).
        # 3: imported Kimi Code sessions keep their post-import activity (G1L-891).
        # 4: Kimi Code forks count only records after their last marker (G1L-900).
        normalization_version=4,
        usage_signals=("cache", "compaction", "aborts", "delegation"),
        qualification=_qualification(
            "kimi",
            "Kimi Code 2.9.0 / Wire 1.5 and kimi-cli 1.52.0 / Wire v1",
            "session state JSON and wire event JSONL",
            "https://github.com/MoonshotAI/kimi-code/tree/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58",
            "Legacy selected model unavailable; imported and forked history "
            "excluded; hashed work directories are not reversed.",
        ),
    ),
    AdapterSpec(
        "mistral-vibe",
        MistralVibeAdapter,
        ".vibe",
        (
            "logs/session/*/meta.json",
            "logs/session/unified/*/meta.json",
            "logs/session/unified/*/listing-summary.json",
            "logs/session/unified/*/CURRENT",
        ),
        documented_source="~/.vibe/logs/session/",
        home_overrides=(
            HomeOverride(
                "MISTRAL_VIBE_SESSION_ROOT",
                markers=(
                    "*/meta.json",
                    "unified/*/meta.json",
                    "unified/*/listing-summary.json",
                    "unified/*/CURRENT",
                ),
                adapter_type=MistralVibeSessionRootAdapter,
                allow_relative=True,
            ),
            HomeOverride("VIBE_HOME"),
        ),
        token_semantics="conversation-aggregate",
        subagent_ownership="child",
        normalization_version=2,
        usage_signals=("cache", "compaction", "delegation"),
        qualification=_qualification(
            "mistral-vibe",
            "CLI 3.2.1 and 2.25.0 layouts",
            "session meta JSON and messages JSONL",
            "https://github.com/mistralai/mistral-vibe/tree/v3.2.1",
            "Assistant-message call counts with session-aggregate tokens; no timing "
            "or historical model attribution.",
        ),
    ),
    AdapterSpec(
        "opencode",
        OpenCodeAdapter,
        ".local/share/opencode",
        OPENCODE_DATABASE_MARKERS,
        documented_source="~/.local/share/opencode/",
        home_overrides=(_OPENCODE_HOME,),
        token_semantics="additive",
        normalization_version=3,
        usage_signals=("cache", "compaction", "aborts", "toolOutcomes"),
        qualification=_qualification(
            "opencode",
            "CLI 2.4.4 session_v2 and CLI 1.18.23 tables",
            "SQLite sessions with message/part, projection, and usage-event records",
            "https://github.com/anomalyco/opencode/tree/v2.4.4",
            "No pre-v2 JSON, context windows, or costs. "
            "Event-only usage has no model or turn.",
        ),
    ),
    AdapterSpec(
        "openhands",
        OpenHandsAdapter,
        ".openhands",
        # The second marker accepts a conversations directory given directly.
        ("conversations/*/base_state.json", "*/base_state.json"),
        documented_source=(
            "~/.openhands/conversations/ and ~/.openhands/agent-canvas/conversations/"
        ),
        local_homes=(
            SourceHome(
                ".openhands",
                (
                    HomeOverride(
                        "OPENHANDS_CONVERSATIONS_DIR",
                        markers=("*/base_state.json",),
                        adapter_type=OpenHandsConversationDirectoryAdapter,
                    ),
                    HomeOverride("OPENHANDS_PERSISTENCE_DIR"),
                ),
            ),
            # Agent Canvas 1.48.0 local backend (agent server 1.66.0). Both
            # adapters read this store as a conversations directory.
            SourceHome(
                ".openhands/agent-canvas/conversations",
                (HomeOverride("OH_CONVERSATIONS_PATH"),),
                ("*/base_state.json",),
            ),
        ),
        token_semantics="additive",
        # 2: per-response dedup keys, fork and ACP usage rules (G1L-899).
        normalization_version=2,
        usage_signals=("cache", "compaction", "aborts"),
        qualification=_qualification(
            "openhands",
            "CLI 1.16.0 and Agent Canvas 1.48.0 / agent server 1.66.0",
            "SDK base state and event JSON, agent server metadata",
            "https://github.com/OpenHands/software-agent-sdk/tree/8d806dc2013070807f9666785c4e3f463ea1708a",
            "Local persistence only; no cloud conversations or delegates; "
            "fork usage without a per-call response ID and all ACP fork usage "
            "excluded.",
            qualified_on="2026-12-04",
        ),
    ),
    AdapterSpec(
        "pi",
        PiAdapter,
        ".pi/agent",
        (PI_SESSION_GLOB,),
        source_matcher=has_pi_workspace_journal,
        documented_source="~/.pi/agent/sessions/",
        home_overrides=(
            HomeOverride(
                "PI_CODING_AGENT_SESSION_DIR",
                markers=("*.jsonl",),
                adapter_type=PiSessionDirectoryAdapter,
            ),
            HomeOverride("PI_CODING_AGENT_DIR"),
        ),
        token_semantics="additive",
        usage_signals=("cache", "compaction", "aborts"),
        qualification=_qualification(
            "pi",
            "Pi 1.8.0 / session schema v3",
            "branched session JSONL",
            "https://github.com/earendil-works/pi/tree/867444aa64f64a5dd69efe74a620530fa5fd37ea",
            "All branches counted; no branch graph, context windows, or durations.",
        ),
    ),
    AdapterSpec(
        "plandex",
        PlandexAdapter,
        "/plandex-server",
        ("orgs/*/plans/*/conversation",),
        documented_source="/plandex-server",
        home_overrides=(HomeOverride("PLANDEX_BASE_DIR"),),
        token_semantics="additive",
        usage_signals=("aborts",),
        qualification=_qualification(
            "plandex",
            "conversation JSON (unversioned)",
            "self-hosted conversation JSON",
            "https://github.com/plandex-ai/plandex/tree/e2d772072efadbe41d2946d97d79be55532dbab5",
            "Offline self-hosted copy only; models and tools unavailable.",
        ),
    ),
    AdapterSpec(
        "qwen",
        QwenAdapter,
        ".qwen",
        ("projects/*/chats",),
        documented_source="~/.qwen/projects/",
        home_overrides=(
            HomeOverride("QWEN_RUNTIME_DIR"),
            HomeOverride("QWEN_HOME"),
        ),
        token_semantics="additive",
        usage_signals=("cache", "compaction"),
        qualification=_qualification(
            "qwen",
            "CLI 0.29.3",
            "active-branch chat JSONL",
            "https://github.com/QwenLM/qwen-code/tree/v0.29.3",
            "Archived and sidechain sessions excluded; cache writes unavailable.",
        ),
    ),
)


def resolve_adapter_spec(name: str) -> AdapterSpec | None:
    """Resolve a canonical provider name or documented alias."""
    return next(
        (spec for spec in ADAPTER_SPECS if name == spec.name or name in spec.aliases),
        None,
    )


@dataclass(frozen=True, slots=True)
class LocalSources:
    paths: tuple[Path, ...]
    home_unavailable: bool = False
    adapter_type: type[Adapter] | None = None


def _check_directory(path: Path) -> None:
    if not S_ISDIR(path.stat().st_mode) or not os.access(path, os.R_OK | os.X_OK):
        raise OSError


def _override_values(override: HomeOverride) -> list[str]:
    value = os.environ.get(override.variable, "")
    if override.comma_separated:
        return [item for part in value.split(",") if (item := part.strip())]
    return [value] if value.strip() else []


def _override_path(
    value: str, suffix: str, *, allow_relative: bool = False
) -> Path | None:
    root = Path(value).expanduser()
    if not allow_relative and not root.is_absolute():
        raise ValueError
    root = root.resolve(strict=True)
    _check_directory(root)
    if not suffix:
        return root
    # A shared root may exist even when this provider has never written its store.
    try:
        path = root / suffix
        _check_directory(path)
    except FileNotFoundError:
        return None
    return path


def detect_local_sources(
    spec: AdapterSpec, *, for_collection: bool = False
) -> LocalSources:
    """Detect stores while keeping environment values and path errors private."""
    if spec.adapter_type is OpenCodeAdapter:
        value = os.environ.get("OPENCODE_DB")
        if value is not None:
            return _detect_opencode_database(spec, value)

    # Canonical identity deduplicates aliases. Keep the original leaf for stores
    # whose adapter distinguishes layouts by directory name.
    paths: dict[tuple[Path, tuple[str, ...]], Path] = {}
    home_unavailable = False
    adapter_type: type[Adapter] | None = None
    for store in spec.local_homes or (
        SourceHome(spec.default_home, spec.home_overrides),
    ):
        markers = store.markers or spec.markers
        for override in store.overrides:
            candidates = _override_values(override)
            if not candidates:
                continue
            selected_markers = override.markers or markers
            for candidate in candidates:
                try:
                    path = _override_path(
                        candidate,
                        override.suffix,
                        allow_relative=override.allow_relative,
                    )
                    if path is not None and has_provider_data(
                        spec,
                        path,
                        for_collection=for_collection,
                        markers=override.markers or store.markers,
                    ):
                        canonical = path.resolve(strict=True)
                        paths.setdefault((canonical, selected_markers), path)
                        if override.adapter_type is not None:
                            adapter_type = override.adapter_type
                except (OSError, RuntimeError, ValueError):
                    home_unavailable = True
            break
        else:
            try:
                path = Path(store.default)
                if not path.is_absolute():
                    path = Path.home() / path
                canonical = path.resolve(strict=True)
                _check_directory(canonical)
                if has_provider_data(
                    spec, path, for_collection=for_collection, markers=store.markers
                ):
                    paths.setdefault(
                        (canonical, markers), path if store.markers else canonical
                    )
            except (OSError, RuntimeError, ValueError):
                continue
    return LocalSources(tuple(paths.values()), home_unavailable, adapter_type)


def _detect_opencode_database(spec: AdapterSpec, value: str) -> LocalSources:
    if not value.strip() or value == ":memory:":
        return LocalSources((), home_unavailable=True)
    try:
        path = Path(value)
        if not path.is_absolute():
            candidates = _override_values(_OPENCODE_HOME)
            home = (
                _override_path(candidates[0], _OPENCODE_HOME.suffix)
                if candidates
                else Path.home() / spec.default_home
            )
            if home is None:
                return LocalSources((), home_unavailable=True)
            path = home / path
        path = Path(os.path.abspath(path))
        # Keep the database leaf unresolved so the shared reader can reject links.
        validate_database_override(path)
    except ProviderFileTypeError:
        return LocalSources((), home_unavailable=True)
    except (ProviderDataLimitError, ProviderSQLiteSourceError) as error:
        if (
            isinstance(error, ProviderSQLiteInvalidHeaderError)
            and not error.has_wal_sidecars
        ):
            return LocalSources((), home_unavailable=True)
        # Keep the explicit selection so collection can diagnose the source.
        return LocalSources((path,), adapter_type=OpenCodeDatabaseAdapter)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return LocalSources((), home_unavailable=True)
    return LocalSources((path,), adapter_type=OpenCodeDatabaseAdapter)


def has_provider_data(
    spec: AdapterSpec,
    path: Path,
    *,
    for_collection: bool = False,
    markers: tuple[str, ...] = (),
) -> bool:
    """Match the default layout unless the selected store supplies its own markers."""
    if not markers and spec.source_matcher is not None:
        return spec.source_matcher(path)
    return _has_markers(markers or spec.markers, path, for_collection=for_collection)


def _has_markers(markers: tuple[str, ...], path: Path, *, for_collection: bool) -> bool:
    for marker in markers:
        if for_collection and (Path(marker).suffix or Path(marker).name == "CURRENT"):
            if any(glob_provider_files(path, marker)):
                return True
        elif "*" in marker:
            if any(path.glob(marker)):
                return True
        elif (path / marker).exists():
            return True
    return False


def diagnose_provider(
    spec: AdapterSpec, path: Path | None = None
) -> ProviderDiagnostic:
    """Check a detected store without persisting or exposing provider data.

    The store is inspected the way ``collect`` reads it: one snapshot, or the same
    bounded batches when an incremental-capable provider exceeds a limit that
    batches avoid. Only data that collection would actually lose is reported.
    """
    status: CompatibilityStatus
    issues: list[DiagnosticIssue] = []
    local = (
        detect_local_sources(spec)
        if path is None
        else LocalSources((path,) if has_provider_data(spec, path) else ())
    )
    sources = [("local", source) for source in local.paths]
    if not sources:
        status = "degraded" if local.home_unavailable else "no-data"
    else:
        try:
            malformed, oversized, conversations = _inspect_store(
                local.adapter_type or spec.adapter_type, sources
            )
        except UnsupportedProviderFormat:
            status = "unsupported-schema"
        except Exception:  # Provider stores are untrusted; diagnostics stay bounded.
            status = "degraded"
            issues.append("inspection-failed")
        else:
            if malformed:
                issues.append("malformed-records")
            if oversized:
                issues.append("oversized-file")
            if malformed:
                status = "degraded"
            elif oversized:
                status = "oversized"
            elif conversations:
                status = "compatible"
            else:
                status = "detected"
    return ProviderDiagnostic(
        spec.name,
        spec.aliases,
        spec.support,
        status,
        spec.token_semantics,
        tuple(issues),
        local.home_unavailable,
    )


def _inspect_store(
    adapter_type: type[Adapter], sources: list[tuple[str, Path]]
) -> tuple[int, int, bool]:
    """Return malformed records, skipped oversized groups, and conversation presence."""
    adapter = adapter_type()
    try:
        snapshot = adapter.collect(sources, [])
    except Exception as error:
        if not (isinstance(adapter, IncrementalAdapter) and is_batchable_limit(error)):
            raise
    else:
        return snapshot.malformed_records, 0, bool(snapshot.conversations)
    malformed = oversized = 0
    conversations = False
    for batches, batch in enumerate(
        adapter.collect_incrementally(sources, []), start=1
    ):
        if batches > MAX_INCREMENTAL_BATCHES:
            raise ProviderDataLimitError("provider_incremental_batch_limit_exceeded")
        malformed += batch.snapshot.malformed_records
        oversized += batch.oversized_groups
        conversations = conversations or bool(batch.snapshot.conversations)
    return malformed, oversized, conversations
