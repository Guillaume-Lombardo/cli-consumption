"""Claude Code usage normalization shared by the adapter and the status line.

The functions here turn one Anthropic ``usage`` object into normalized counters and
compute the reporting-time deduplication key of a response (ADR 0010). They import
only the standard library and adapter primitives, so ``cli-consumption statusline``
can read the current session transcript with exactly the adapter's semantics
without loading the snapshot models.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from cli_consumption.adapters._primitives import MAX_BIGINT
from cli_consumption.adapters._primitives import basic_label as _label
from cli_consumption.adapters._primitives import counter as _counter


@dataclass(frozen=True, slots=True)
class _UsageCall:
    """Normalized usage billed under one model."""

    model: str
    tokens: dict[str, int]
    cache_write_1h: int | None


def _response_key(
    message: dict[str, Any], event: dict[str, Any]
) -> tuple[str, str] | None:
    """Return the response and request identifiers shared by copies of a response.

    Claude Code copies a response into resumed and forked transcripts under the
    same ``message.id`` and ``requestId``. A response without a message identifier
    cannot be matched across transcripts and is always counted.
    """
    message_id = _label(message.get("id"), 512)
    if message_id is None:
        return None
    return message_id, _label(event.get("requestId"), 512) or ""


def _dedup_key(response: tuple[str, str] | None, position: int) -> str | None:
    """Digest one billed usage of a response for reporting-time deduplication.

    ``position`` separates the executing model's usage (0) from each advisor
    iteration of the same response. Raw identifiers never leave the adapter.
    """
    if response is None:
        return None
    # JSON keeps the encoding unambiguous whatever characters the identifiers hold.
    payload = json.dumps(["claude", *response, position], ensure_ascii=True)
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def _usage(value: dict[str, Any]) -> tuple[dict[str, int], int | None]:
    """Normalize one Anthropic usage object and its one-hour cache-write share.

    ``output_tokens`` stays the inclusive output total. The optional
    ``output_tokens_details.thinking_tokens`` is its reasoning subset, bounded by
    the total when a record is inconsistent; the remainder is visible output.
    """
    uncached = _counter(value.get("input_tokens"))
    cached = _counter(value.get("cache_read_input_tokens"))
    cache_write = _counter(value.get("cache_creation_input_tokens"))
    output = _counter(value.get("output_tokens"))
    details = value.get("output_tokens_details")
    reasoning = min(
        output,
        _counter(details.get("thinking_tokens")) if isinstance(details, dict) else 0,
    )
    input_tokens = min(MAX_BIGINT, uncached + cached + cache_write)
    tokens = {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": cache_write,
        "output_tokens": output,
        "reasoning_output_tokens": reasoning,
        "total_tokens": min(MAX_BIGINT, input_tokens + output),
        "uncached_input_tokens": uncached,
        "visible_output_tokens": output - reasoning,
        "unattributed_tokens": 0,
    }
    return tokens, _cache_write_1h(value.get("cache_creation"), cache_write)


def _cache_write_1h(breakdown: object, cache_write: int) -> int | None:
    """Return the one-hour subset of cache writes, or ``None`` when unreported.

    ``cache_creation_input_tokens`` remains the authoritative cache-write total. A
    missing, non-numeric, or negative one-hour count is unreported rather than a
    measured zero; a count above the total is bounded by it.
    """
    if not isinstance(breakdown, dict):
        return None
    value = breakdown.get("ephemeral_1h_input_tokens")
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or (isinstance(value, float) and not math.isfinite(value))
        or value < 0
    ):
        return None
    return min(int(value), cache_write)


def _advisor_usages(usage: dict[str, Any]) -> tuple[_UsageCall, ...]:
    """Return advisor sub-inferences reported in ``usage.iterations``.

    Advisor iterations are billed under their own model and are excluded from the
    top-level usage, which covers only the executing model. Executor ``message``
    and ``fallback_message`` iterations already make up that top-level usage, and
    server-side ``compaction`` iterations are out of scope, so no other type is
    counted here.
    """
    iterations = usage.get("iterations")
    if not isinstance(iterations, list):
        return ()
    return tuple(
        _UsageCall(_label(iteration.get("model"), 255) or "unknown", *_usage(iteration))
        for iteration in iterations
        if isinstance(iteration, dict) and iteration.get("type") == "advisor_message"
    )


@dataclass(frozen=True, slots=True)
class _ResponseFragment:
    """The usage one transcript event reports for a response.

    Streaming writes several fragments of one response under the same call key. The
    adapter keeps the fragment with the highest ``rank``: a finished response first,
    then the largest token total, then the latest event.
    """

    rank: tuple[bool, int, int]
    usages: tuple[_UsageCall, ...]
    # Transient provider identifiers of the response; only their digest is emitted.
    response: tuple[str, str] | None


def _call_key(event: dict[str, Any], message: dict[str, Any], index: int) -> str:
    """Return the key grouping the fragments of one response within a transcript."""
    return (
        _label(event.get("requestId"), 512)
        or _label(message.get("id"), 512)
        or _label(event.get("uuid"), 512)
        or f"event-{index}"
    )


def _response_fragment(
    event: dict[str, Any], message: dict[str, Any], index: int
) -> _ResponseFragment | None:
    """Normalize the usage of one assistant event, or ``None`` without usage."""
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    model = _label(message.get("model"), 255) or "unknown"
    primary = _UsageCall(model, *_usage(usage))
    usages = (primary, *_advisor_usages(usage))
    rank = (
        message.get("stop_reason") is not None,
        sum(sum(item.tokens.values()) for item in usages),
        index,
    )
    return _ResponseFragment(rank, usages, _response_key(message, event))


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None
