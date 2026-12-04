from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from cli_consumption.adapters._incremental import (
    MAX_INCREMENTAL_BATCHES,
    is_batchable_limit,
)
from cli_consumption.adapters._shared import ProviderDataLimitError, glob_provider_files
from cli_consumption.adapters.aider import AiderAdapter
from cli_consumption.adapters.amazon_q import AmazonQAdapter
from cli_consumption.adapters.amp import AmpAdapter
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
from cli_consumption.adapters.cursor import CursorAdapter
from cli_consumption.adapters.gemini import GeminiAdapter
from cli_consumption.adapters.goose import GooseAdapter
from cli_consumption.adapters.grok import GrokAdapter
from cli_consumption.adapters.kilo import KiloAdapter
from cli_consumption.adapters.kimi import KimiAdapter
from cli_consumption.adapters.mistral_vibe import MistralVibeAdapter
from cli_consumption.adapters.opencode import OpenCodeAdapter
from cli_consumption.adapters.openhands import OpenHandsAdapter
from cli_consumption.adapters.pi import PiAdapter
from cli_consumption.adapters.plandex import PlandexAdapter
from cli_consumption.adapters.qwen import QwenAdapter

SupportStatus = Literal["supported"]
TokenSemantics = Literal[
    "additive", "conversation-aggregate", "context-snapshot", "unavailable"
]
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
    alternate_homes: tuple[tuple[str, str], ...] = ()
    # Increase when this adapter changes the normalization of existing sources.
    normalization_version: int = 1


@dataclass(frozen=True, slots=True)
class ProviderDiagnostic:
    """Privacy-minimized result of checking one local provider store."""

    name: str
    aliases: tuple[str, ...]
    support: SupportStatus
    status: CompatibilityStatus
    token_semantics: TokenSemantics
    issues: tuple[DiagnosticIssue, ...] = ()

    def to_dict(self) -> dict[str, str | list[str]]:
        return {
            "name": self.name,
            "aliases": list(self.aliases),
            "issues": list(self.issues),
            "support": self.support,
            "status": self.status,
            "token_semantics": self.token_semantics,
        }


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
        token_semantics="additive",
        qualification=_qualification(
            "amp",
            "thread mirror (unversioned)",
            "thread JSON",
            "https://web.archive.org/web/20260825165815id_/https://ampcode.com/manual",
            "No subthreads, compactions, reasoning split, or latency.",
        ),
    ),
    AdapterSpec(
        "codex",
        CodexAdapter,
        ".codex",
        ("sessions",),
        documented_source="~/.codex/sessions/",
        token_semantics="additive",
        qualification=_qualification(
            "codex",
            "rollout schema (unversioned)",
            "active and archived session rollout JSONL, plain or Zstandard-compressed",
            "https://github.com/openai/codex/tree/2f761ae8210082c21cdd471131fa2118680a6059",
            "Local rollout metadata from plain JSONL or one "
            "dictionary-free Zstandard frame.",
        ),
        # 2: replicated-call keys for forks and re-emitted token counts (G1L-880).
        normalization_version=2,
    ),
    AdapterSpec(
        "copilot",
        CopilotAdapter,
        ".copilot",
        ("session-state",),
        documented_source="~/.copilot/session-state/",
        token_semantics="conversation-aggregate",
        qualification=_qualification(
            "copilot",
            "CLI 1.0.119 / event schema v1",
            "session event JSONL",
            "https://github.com/github/copilot-cli/tree/v1.0.119",
            "Shutdown aggregates only; no per-turn token attribution; split-journal "
            "archives not followed.",
        ),
    ),
    AdapterSpec(
        "continue",
        ContinueAdapter,
        ".continue",
        ("sessions",),
        documented_source="~/.continue/sessions/",
        token_semantics="additive",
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
        token_semantics="context-snapshot",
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
        documented_source="~/.cursor/",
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
        token_semantics="additive",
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
        documented_source="~/.local/share/goose/sessions/sessions.db",
        token_semantics="additive",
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
        documented_source="~/.grok/sessions/",
        token_semantics="additive",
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
        ".claude",
        ("projects/*/*.jsonl",),
        documented_source="~/.claude/projects/",
        aliases=("claude-code",),
        token_semantics="additive",
        subagent_ownership="child",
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
        token_semantics="additive",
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
        documented_source="~/.local/share/kilo/kilo.db",
        token_semantics="additive",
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
        ("sessions/*/*/wire.jsonl", "sessions/*/session_*/state.json"),
        documented_source="~/.kimi/sessions/ and ~/.kimi-code/sessions/",
        alternate_homes=((".kimi-code", "KIMI_CODE_HOME"),),
        token_semantics="additive",
        qualification=_qualification(
            "kimi",
            "Kimi Code 2.9.0 / Wire 1.5 and kimi-cli 1.52.0 / Wire v1",
            "session state JSON and wire event JSONL",
            "https://github.com/MoonshotAI/kimi-code/tree/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58",
            "Legacy selected model unavailable; imported sessions excluded; hashed "
            "work directories are not reversed.",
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
        token_semantics="conversation-aggregate",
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
        ("opencode.db",),
        documented_source="~/.local/share/opencode/opencode.db",
        token_semantics="additive",
        qualification=_qualification(
            "opencode",
            "CLI 2.4.4 session_v2 and CLI 1.18.23 tables",
            "SQLite session plus current message/part or projection records",
            "https://github.com/anomalyco/opencode/tree/v2.4.4",
            "No pre-v2 JSON, event-only usage, context windows, or costs.",
        ),
    ),
    AdapterSpec(
        "openhands",
        OpenHandsAdapter,
        ".openhands",
        ("conversations/*/base_state.json",),
        documented_source="~/.openhands/conversations/",
        token_semantics="additive",
        qualification=_qualification(
            "openhands",
            "CLI 1.16.0",
            "SDK base state and event JSON",
            "https://github.com/OpenHands/OpenHands-CLI/tree/1.16.0",
            "Local SDK persistence only; no cloud conversations or delegates.",
        ),
    ),
    AdapterSpec(
        "pi",
        PiAdapter,
        ".pi/agent",
        ("sessions",),
        documented_source="~/.pi/agent/sessions/",
        token_semantics="additive",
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
        token_semantics="additive",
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
        token_semantics="additive",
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


def default_source_path(spec: AdapterSpec, home: Path | None = None) -> Path:
    """Return the provider's local source path without requiring it to exist."""
    return _source_path(spec.default_home, home)


def _source_path(source: str, home: Path | None) -> Path:
    path = Path(source).expanduser()
    if not path.is_absolute():
        path = (home or Path.home()) / path
    return path.resolve()


def default_source_paths(
    spec: AdapterSpec, home: Path | None = None
) -> tuple[Path, ...]:
    """Return all default local stores, honoring overrides only for the local home."""
    paths = [default_source_path(spec, home)]
    for directory, variable in spec.alternate_homes:
        override = os.environ.get(variable, "") if home is None else ""
        paths.append(
            Path(override).expanduser().resolve()
            if override.strip()
            else _source_path(directory, home)
        )
    return tuple(dict.fromkeys(paths))


def has_provider_data(
    spec: AdapterSpec, path: Path, *, for_collection: bool = False
) -> bool:
    """Return whether a source contains any of the provider's detection markers."""
    for marker in spec.markers:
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
    sources = [
        ("local", source)
        for source in ((path,) if path is not None else default_source_paths(spec))
        if has_provider_data(spec, source)
    ]
    if not sources:
        status = "no-data"
    else:
        try:
            malformed, oversized, conversations = _inspect_store(spec, sources)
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
    )


def _inspect_store(
    spec: AdapterSpec, sources: list[tuple[str, Path]]
) -> tuple[int, int, bool]:
    """Return malformed records, skipped oversized groups, and conversation presence."""
    adapter = spec.adapter_type()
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
