"""Provider adapters, imported on first use.

Exports resolve lazily so that importing one adapter submodule, such as the
dependency-free Claude usage helpers used by ``cli-consumption statusline``, does not
load every provider adapter.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cli_consumption.adapters.aider import AiderAdapter as AiderAdapter
    from cli_consumption.adapters.amazon_q import AmazonQAdapter as AmazonQAdapter
    from cli_consumption.adapters.amp import AmpAdapter as AmpAdapter
    from cli_consumption.adapters.claude import ClaudeAdapter as ClaudeAdapter
    from cli_consumption.adapters.cline import ClineAdapter as ClineAdapter
    from cli_consumption.adapters.codex import CodexAdapter as CodexAdapter
    from cli_consumption.adapters.continue_cli import ContinueAdapter as ContinueAdapter
    from cli_consumption.adapters.copilot import CopilotAdapter as CopilotAdapter
    from cli_consumption.adapters.crush import CrushAdapter as CrushAdapter
    from cli_consumption.adapters.cursor import CursorAdapter as CursorAdapter
    from cli_consumption.adapters.gemini import GeminiAdapter as GeminiAdapter
    from cli_consumption.adapters.goose import GooseAdapter as GooseAdapter
    from cli_consumption.adapters.grok import GrokAdapter as GrokAdapter
    from cli_consumption.adapters.kilo import KiloAdapter as KiloAdapter
    from cli_consumption.adapters.kimi import KimiAdapter as KimiAdapter
    from cli_consumption.adapters.mistral_vibe import (
        MistralVibeAdapter as MistralVibeAdapter,
    )
    from cli_consumption.adapters.opencode import OpenCodeAdapter as OpenCodeAdapter
    from cli_consumption.adapters.openhands import OpenHandsAdapter as OpenHandsAdapter
    from cli_consumption.adapters.pi import PiAdapter as PiAdapter
    from cli_consumption.adapters.plandex import PlandexAdapter as PlandexAdapter
    from cli_consumption.adapters.qwen import QwenAdapter as QwenAdapter

_EXPORTS = {
    "AiderAdapter": "aider",
    "AmazonQAdapter": "amazon_q",
    "AmpAdapter": "amp",
    "ClaudeAdapter": "claude",
    "ClineAdapter": "cline",
    "CodexAdapter": "codex",
    "ContinueAdapter": "continue_cli",
    "CopilotAdapter": "copilot",
    "CrushAdapter": "crush",
    "CursorAdapter": "cursor",
    "GeminiAdapter": "gemini",
    "GooseAdapter": "goose",
    "GrokAdapter": "grok",
    "KiloAdapter": "kilo",
    "KimiAdapter": "kimi",
    "MistralVibeAdapter": "mistral_vibe",
    "OpenCodeAdapter": "opencode",
    "OpenHandsAdapter": "openhands",
    "PiAdapter": "pi",
    "PlandexAdapter": "plandex",
    "QwenAdapter": "qwen",
}

__all__ = [
    "AiderAdapter",
    "AmazonQAdapter",
    "AmpAdapter",
    "ClaudeAdapter",
    "ClineAdapter",
    "CodexAdapter",
    "ContinueAdapter",
    "CopilotAdapter",
    "CrushAdapter",
    "CursorAdapter",
    "GeminiAdapter",
    "GooseAdapter",
    "GrokAdapter",
    "KiloAdapter",
    "KimiAdapter",
    "MistralVibeAdapter",
    "OpenCodeAdapter",
    "OpenHandsAdapter",
    "PiAdapter",
    "PlandexAdapter",
    "QwenAdapter",
]


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(name)
    value = getattr(import_module(f"{__name__}.{module}"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
