"""Exact wire-name and finite dimension mappings for native CLI metrics."""

from dataclasses import dataclass

TOKEN_KINDS = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "tool_tokens",
        "total_tokens",
    }
)


@dataclass(frozen=True, slots=True)
class Instrument:
    provider: str
    kind: str
    unit: str = ""
    attribute: str = ""
    values: tuple[tuple[str, str], ...] = ()
    scale: int = 1
    histogram: bool = False

    def normalize_kind(self, value: str | None) -> str | None:
        if self.attribute:
            return dict(self.values).get(value) if value is not None else None
        return self.kind


_LINES = (("added", "lines_added"), ("removed", "lines_removed"))
METRICS = {
    "claude_code.session.count": Instrument("claude", "sessions"),
    "claude_code.token.usage": Instrument(
        "claude",
        "",
        "tokens",
        "type",
        (
            ("input", "input_tokens"),
            ("output", "output_tokens"),
            ("cacheRead", "cache_read_tokens"),
            ("cacheCreation", "cache_write_tokens"),
        ),
    ),
    "claude_code.cost.usage": Instrument(
        "claude", "cost_microusd", "USD", scale=1_000_000
    ),
    "claude_code.lines_of_code.count": Instrument("claude", "", "", "type", _LINES),
    "claude_code.commit.count": Instrument("claude", "commits"),
    "claude_code.pull_request.count": Instrument("claude", "pull_requests"),
    "claude_code.code_edit_tool.decision": Instrument(
        "claude",
        "",
        "",
        "decision",
        (("accept", "edit_accepts"), ("reject", "edit_rejects")),
    ),
    "claude_code.active_time.total": Instrument(
        "claude", "active_time_ms", "s", scale=1000
    ),
    "codex.turn.token_usage": Instrument(
        "codex",
        "",
        "",
        "token_type",
        (
            ("input", "input_tokens"),
            ("output", "output_tokens"),
            ("cached_input", "cache_read_tokens"),
            ("cache_write_input", "cache_write_tokens"),
            ("reasoning_output", "reasoning_tokens"),
            ("total", "total_tokens"),
        ),
        histogram=True,
    ),
    "codex.turn.cost_microusd": Instrument("codex", "cost_microusd"),
    "gemini_cli.session.count": Instrument("gemini", "sessions"),
    "gemini_cli.token.usage": Instrument(
        "gemini",
        "",
        "",
        "type",
        (
            ("input", "input_tokens"),
            ("output", "output_tokens"),
            ("cache", "cache_read_tokens"),
            ("thought", "reasoning_tokens"),
            ("tool", "tool_tokens"),
        ),
    ),
    "gemini_cli.lines.changed": Instrument("gemini", "", "", "type", _LINES),
}

SESSION_ATTRIBUTE = {
    "claude": "session.id",
    "codex": "conversation.id",
    "gemini": "session.id",
}

# These dimensions can distinguish series emitted in the same interval. Only
# their bounded, domain-separated digest is persisted, never the source labels.
SERIES_ATTRIBUTES = frozenset(
    {
        "service.instance.id",
        "model",
        "query_source",
        "speed",
        "effort",
        "agent.name",
        "skill.name",
        "plugin.name",
        "marketplace.name",
        "mcp_server.name",
        "mcp_tool.name",
        "start_type",
        "tool_name",
        "language",
        "decision_source",
        "function_name",
        "source",
        "app.version",
        "tmp_mem_enabled",
        "turn.id",
        "turn.interrupted",
        "reasoning_effort",
        "auth_mode",
        "originator",
        "session_source",
        "service_name",
    }
)

# Standard exporter metadata accepted and discarded before storage.
DISCARDED_ATTRIBUTES = frozenset(
    {
        "service.name",
        "service.version",
        "telemetry.sdk.name",
        "telemetry.sdk.language",
        "telemetry.sdk.version",
        "telemetry.sdk.distro.name",
        "telemetry.sdk.distro.version",
        "process.pid",
        "process.executable.name",
        "process.executable.path",
        "process.command",
        "process.command_line",
        "process.command_args",
        "process.owner",
        "host.name",
        "host.id",
        "installation.id",
        "interactive",
        "auth_type",
        "experiments.ids",
        "os",
        "os_version",
        "process.runtime.name",
        "process.runtime.version",
        "process.runtime.description",
        "os.type",
        "os.version",
        "os.name",
        "os.description",
        "host.arch",
        "env",
        "deployment.environment",
        "deployment.environment.name",
        "app.entrypoint",
        "terminal.type",
        "user.id",
        "user.account_id",
        "ccr.session.id",
        "user.groups",
        "identity.source",
        "vcs.repository.url.full",
        "vcs.owner.name",
        "vcs.repository.name",
        "vcs.provider.name",
        "type",
        "token_type",
        "decision",
    }
)
