"""Claude Code status line: one short usage line computed in well under 100 ms.

Claude Code runs the configured command after each assistant message and passes a
JSON description of the session on stdin (https://code.claude.com/docs/en/statusline,
schema checked on 2026-12-04). That JSON is untrusted input. It is read once, bounded
in size and depth, decoded strictly, and only these fields are used:

- ``session_id`` selects the current Claude Code conversation in the local database
  and names the current transcript file;
- ``transcript_path`` locates that transcript, accepted only inside a Claude Code
  ``projects`` directory and only when its file name is ``<session_id>.jsonl``;
- ``rate_limits.five_hour`` and ``rate_limits.seven_day`` (percentage used and reset
  time) are displayed as they are.

Output consists of numbers and fixed words only. With --record-quotas, only
validated quota percentages and resets are stored locally after the line is flushed.
The documented gateway spend limit is also read in this mode, excluding amounts
and period labels.

No collection runs. Totals come from the local SQLite database, opened read-only,
plus a bounded read of the end of the current session transcript for responses not
yet collected. Session and daily totals cover Claude Code only and count each
deduplicated model call once, as ``cli-consumption report`` does (ADR 0010). Costs
are estimates at public API list prices (ADR 0008): ``n/a`` when no call can be
priced, never zero, and prefixed with ``>=`` when some calls with tokens have no
price.

This module deliberately avoids SQLAlchemy, Typer, and Pydantic: importing them
alone exceeds the latency budget.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import stat
import sys
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta, tzinfo
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal
from typing import Any, BinaryIO

from cli_consumption.adapters._claude_usage import (
    _call_key,
    _dedup_key,
    _response_fragment,
    _ResponseFragment,
    _timestamp,
)
from cli_consumption.pricing import (
    CallTokens,
    PriceTable,
    bundled_pricing,
    call_rates,
    price_counters,
)
from cli_consumption.statusline_quota import (
    MAX_SPEND_PERCENT,
    QuotaWindow,
    record_local_quotas,
)
from cli_consumption.timestamps import canonical_timestamp

PROVIDER = "claude"
MAX_STDIN_BYTES = 256 * 1024
MAX_STDIN_DEPTH = 16
MAX_STDIN_NODES = 20_000
MAX_SESSION_ID_LENGTH = 128
MAX_PATH_LENGTH = 4_096
# The end of the transcript read for responses not collected yet.
MAX_TRANSCRIPT_TAIL_BYTES = 2 * 1024 * 1024
MAX_TRANSCRIPT_LINE_BYTES = 1024 * 1024
DATABASE_BUSY_TIMEOUT_SECONDS = 0.05
SEGMENTS = ("session", "today", "cache", "cost", "quota")
DEFAULT_FORMAT = ",".join(SEGMENTS)
SEPARATOR = " · "
NOT_AVAILABLE = "n/a"
LOWER_BOUND = ">="
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_JSON_NESTING_MARKER = re.compile(rb'\\.|["{}\[\]]', re.DOTALL)
_TOKEN_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "uncached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "visible_output_tokens",
    "unattributed_tokens",
    "total_tokens",
)
_QUOTA_WINDOWS = (
    ("five_hour", "5h", timedelta(hours=5)),
    ("seven_day", "7d", timedelta(days=7)),
)
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_CENT = Decimal("0.01")
_DIM = "\x1b[2m"
_GREEN = "\x1b[32m"
_YELLOW = "\x1b[33m"
_RED = "\x1b[31m"
_RESET = "\x1b[0m"


class StatusLineError(ValueError):
    """An invalid command-line option; the code never echoes stdin content."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


# Input.


@dataclass(frozen=True, slots=True)
class StatusInput:
    """The only values taken from the Claude Code status JSON."""

    session_id: str | None = None
    transcript_path: str | None = None
    quotas: tuple[QuotaWindow, ...] = ()


class _InvalidInput(ValueError):
    pass


def read_stdin(stream: BinaryIO | None) -> bytes:
    """Read at most one byte more than the limit; a terminal provides no input."""
    if stream is None:
        return b""
    try:
        if stream.isatty():
            return b""
        return stream.read(MAX_STDIN_BYTES + 1) or b""
    except (OSError, ValueError):
        return b""


def parse_status_input(
    data: bytes, now: datetime, *, include_spend: bool = False
) -> StatusInput:
    """Decode the status JSON strictly; any violation yields an empty input."""
    if not data or len(data) > MAX_STDIN_BYTES:
        return StatusInput()
    if _stdin_nesting_exceeds_limit(data):
        return StatusInput()
    try:
        document = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        _check_shape(document)
    except (_InvalidInput, ValueError, RecursionError):
        return StatusInput()
    if not isinstance(document, dict):
        return StatusInput()
    session_id = _session_id(document.get("session_id"))
    transcript = document.get("transcript_path")
    transcript_path = (
        transcript
        if session_id is not None
        and isinstance(transcript, str)
        and 0 < len(transcript) <= MAX_PATH_LENGTH
        and "\x00" not in transcript
        else None
    )
    return StatusInput(
        session_id=session_id,
        transcript_path=transcript_path,
        quotas=_quotas(document.get("rate_limits"), now, include_spend=include_spend),
    )


def _stdin_nesting_exceeds_limit(data: bytes) -> bool:
    """Reject excess container nesting before the JSON decoder allocates it."""
    depth = 0
    in_string = False
    for match in _JSON_NESTING_MARKER.finditer(data):
        marker = match[0]
        if marker == b'"':
            in_string = not in_string
        elif not in_string:
            if marker in (b"{", b"["):
                depth += 1
                if depth > MAX_STDIN_DEPTH:
                    return True
            elif marker in (b"}", b"]"):
                depth -= 1
    return False


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _InvalidInput
        result[key] = value
    return result


def _reject_constant(_: str) -> Any:
    raise _InvalidInput


def _check_shape(document: object) -> None:
    """Bound nesting depth and node count without recursion."""
    pending: list[tuple[object, int]] = [(document, 1)]
    nodes = 0
    while pending:
        value, depth = pending.pop()
        nodes += 1
        if depth > MAX_STDIN_DEPTH or nodes > MAX_STDIN_NODES:
            raise _InvalidInput
        if isinstance(value, dict):
            pending.extend((item, depth + 1) for item in value.values())
        elif isinstance(value, list):
            pending.extend((item, depth + 1) for item in value)


def _session_id(value: object) -> str | None:
    if (
        isinstance(value, str)
        and len(value) <= MAX_SESSION_ID_LENGTH
        and _SESSION_ID.fullmatch(value)
    ):
        return value
    return None


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _quotas(
    value: object, now: datetime, *, include_spend: bool
) -> tuple[QuotaWindow, ...]:
    if not isinstance(value, dict):
        return ()
    windows: list[QuotaWindow] = []
    definitions = _QUOTA_WINDOWS
    if include_spend:
        definitions += (("spend_limit", "spend", timedelta(days=31)),)
    for key, label, duration in definitions:
        window = value.get(key)
        if not isinstance(window, dict):
            continue
        used = _finite_number(window.get("used_percentage"))
        maximum = MAX_SPEND_PERCENT if label == "spend" else 100
        if used is None or not 0 <= used <= maximum:
            continue
        resets_at: datetime | None = None
        epoch = _finite_number(window.get("resets_at"))
        if epoch is not None:
            try:
                resets_at = datetime.fromtimestamp(epoch, UTC)
            except (OverflowError, OSError, ValueError):
                resets_at = None
        if resets_at is not None:
            if resets_at <= now:
                # Claude Code drops a window once it resets: this one is stale.
                continue
            if resets_at - now > duration + timedelta(hours=1):
                resets_at = None
        if label == "spend" and resets_at is None:
            continue
        windows.append(QuotaWindow(label, used, resets_at))
    return tuple(windows)


# Totals.


@dataclass(slots=True)
class _Call:
    """One response usage read from the transcript tail, content discarded."""

    timestamp: datetime | None
    model: str
    tokens: dict[str, int]
    cache_write_1h: int | None
    dedup_key: str | None


@dataclass(slots=True)
class Total:
    """Deduplicated Claude Code usage; ``complete`` is false for a lower bound."""

    total_tokens: int = 0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cost: Decimal = field(default_factory=Decimal)
    priced_calls: int = 0
    unpriced_calls: int = 0
    complete: bool = True

    def add(self, call: _Call, pricing: PriceTable) -> None:
        tokens = call.tokens
        self.input_tokens += tokens["input_tokens"]
        self.cache_read_tokens += tokens["cached_input_tokens"]
        self.total_tokens += tokens["total_tokens"]
        cost = pricing.call_cost(
            call.model,
            CallTokens(
                input=tokens["input_tokens"],
                cache_read=tokens["cached_input_tokens"],
                cache_write=tokens["cache_write_input_tokens"],
                uncached_input=tokens["uncached_input_tokens"],
                output=tokens["output_tokens"],
                reasoning=tokens["reasoning_output_tokens"],
                visible_output=tokens["visible_output_tokens"],
                unattributed=tokens["unattributed_tokens"],
                cache_write_1h=call.cache_write_1h,
            ),
        )
        self._priced(cost, 1, 1 if tokens["total_tokens"] > 0 else 0)

    def _priced(self, cost: Decimal | None, calls: int, measured: int) -> None:
        if cost is not None:
            self.priced_calls += calls
            self.cost += cost
        else:
            # A call without any token has nothing to price: no lower bound.
            self.unpriced_calls += measured

    @property
    def cache_rate(self) -> float | None:
        if self.input_tokens <= 0:
            return None
        return self.cache_read_tokens / self.input_tokens

    @property
    def estimated_cost(self) -> Decimal | None:
        return self.cost if self.priced_calls else None


@dataclass(slots=True)
class Usage:
    session: Total | None = None
    today: Total | None = None


@dataclass(slots=True)
class _Session:
    """The stored session: its deduplicated total and its latest call."""

    total: Total
    latest: datetime | None


# A call is a replica when another call with the same key precedes it in the owner
# order of ``reporting.replicated_calls``: untimed calls last, then timestamp,
# conversation ID, sequence, and call ID, all compared as binary strings.
_REPLICA = """EXISTS (
    SELECT 1 FROM model_calls AS o
    WHERE c.dedup_key IS NOT NULL
      AND o.dedup_key = c.dedup_key
      AND o.id != c.id
      AND (
        (o.timestamp IS NOT NULL AND c.timestamp IS NULL)
        OR (
          (o.timestamp IS NULL) = (c.timestamp IS NULL)
          AND (COALESCE(o.timestamp, ''), o.conversation_id, o.sequence, o.id)
            < (COALESCE(c.timestamp, ''), c.conversation_id, c.sequence, c.id)
        )
      )
)"""
_ONE_HOUR = "COALESCE(c.cache_write_1h_input_tokens, 0)"
# The validation of ``pricing.price_call``; such calls are never priced.
_INVALID = f"""(
    c.input_tokens < 0 OR c.cached_input_tokens < 0
    OR c.cache_write_input_tokens < 0 OR c.uncached_input_tokens < 0
    OR c.output_tokens < 0 OR c.reasoning_output_tokens < 0
    OR c.visible_output_tokens < 0 OR c.unattributed_tokens != 0
    OR c.input_tokens != c.uncached_input_tokens + c.cached_input_tokens
        + c.cache_write_input_tokens
    OR c.output_tokens != c.visible_output_tokens + c.reasoning_output_tokens
    OR (c.input_tokens = 0 AND c.output_tokens = 0)
    OR {_ONE_HOUR} < 0 OR {_ONE_HOUR} > c.cache_write_input_tokens
)"""
# Counters priced linearly by ``pricing.price_counters``, in its order.
_PRICED_COUNTERS = (
    "c.uncached_input_tokens",
    "c.cached_input_tokens",
    f"c.cache_write_input_tokens - {_ONE_HOUR}",
    _ONE_HOUR,
    "c.visible_output_tokens",
    "c.reasoning_output_tokens",
)
_GROUP_KEYS = 3 + len(_PRICED_COUNTERS)


def _aggregate_query(tiers: int, where: str) -> str:
    """Group calls whose summed counters price exactly like each call alone.

    Calls share a model, a long-context tier (how many price thresholds their input
    exceeds), validity, and which priced counters are non-zero. ``pricing`` is
    linear within such a group, so summing first loses nothing.
    """
    tier = " + ".join(
        ["0", *(f"(c.input_tokens > ?{index})" for index in range(1, tiers + 1))]
    )
    flags = ", ".join(f"({counter}) != 0" for counter in _PRICED_COUNTERS)
    sums = ", ".join(f"SUM({counter})" for counter in _PRICED_COUNTERS)
    return f"""
SELECT c.model, {tier}, {_INVALID}, {flags},
       COUNT(*), SUM(c.total_tokens > 0), SUM(c.input_tokens),
       SUM(c.cached_input_tokens), SUM(c.total_tokens), {sums}
FROM model_calls AS c JOIN conversations AS v ON v.id = c.conversation_id
WHERE v.provider = ?{tiers + 1} AND {where} AND NOT {_REPLICA}
GROUP BY {", ".join(str(index) for index in range(1, _GROUP_KEYS + 1))}
"""


class _DatabaseUnavailable(Exception):
    pass


def sqlite_path(database: str) -> str | None:
    """Return the local SQLite file named by ``database``, or ``None``.

    Plain paths and ``sqlite:///`` URLs without query are supported. Other URLs,
    PostgreSQL included, would need SQLAlchemy and its driver, whose import alone
    exceeds the latency budget: the database totals are then unavailable.
    """
    if "://" in database:
        prefix = "sqlite:///"
        if not database.startswith(prefix) or "?" in database:
            return None
        database = database[len(prefix) :]
    if not database or database == ":memory:" or database.startswith("file:"):
        return None
    try:
        return os.path.abspath(os.path.expanduser(database))
    except (RuntimeError, ValueError, OSError):
        return None


def _file_uri(path: str, *, mode: str = "ro") -> str:
    """Build a SQLite URI without importing ``urllib`` (``Path.as_uri`` does)."""
    if os.name == "nt":  # pragma: no cover - exercised on Windows only
        path = "/" + path.replace("\\", "/")
    escaped = path.replace("%", "%25").replace("?", "%3f").replace("#", "%23")
    return f"file:{escaped}?mode={mode}"


def _connect(path: str) -> sqlite3.Connection:
    """Open an existing database read-only; it is never created or written."""
    try:
        info = os.stat(path)
    except (OSError, ValueError) as error:
        raise _DatabaseUnavailable from error
    if not stat.S_ISREG(info.st_mode):
        raise _DatabaseUnavailable
    try:
        connection = sqlite3.connect(
            _file_uri(path), uri=True, timeout=DATABASE_BUSY_TIMEOUT_SECONDS
        )
    except (sqlite3.Error, ValueError, OSError) as error:
        raise _DatabaseUnavailable from error
    try:
        connection.execute("PRAGMA query_only = 1")
        # One read transaction gives every query the same snapshot, even while a
        # collection commits.
        connection.execute("BEGIN")
    except sqlite3.Error as error:
        connection.close()
        raise _DatabaseUnavailable from error
    return connection


class _Aggregator:
    """Price grouped database calls with the bundled price table."""

    def __init__(self, connection: sqlite3.Connection, pricing: PriceTable) -> None:
        self.connection = connection
        self.pricing = pricing
        self.thresholds = tuple(
            sorted(
                {
                    price.long_context.above_input_tokens
                    for price in pricing.models.values()
                    if price.long_context is not None
                }
            )
        )

    def execute(self, query: str, parameters: Sequence[object]) -> list[Any]:
        try:
            return self.connection.execute(query, parameters).fetchall()
        except sqlite3.Error as error:
            raise _DatabaseUnavailable from error

    def total(self, where: str, parameters: Sequence[object]) -> Total:
        total = Total()
        rows = self.execute(
            _aggregate_query(len(self.thresholds), where),
            (*self.thresholds, PROVIDER, *parameters),
        )
        for row in rows:
            model, tier, invalid = row[0], _integer(row[1]), row[2]
            calls, measured, inputs, cached, tokens = (
                _integer(value) for value in row[_GROUP_KEYS : _GROUP_KEYS + 5]
            )
            counters = [_integer(value) for value in row[_GROUP_KEYS + 5 :]]
            total.input_tokens += inputs
            total.cache_read_tokens += cached
            total.total_tokens += tokens
            total._priced(
                None if invalid else self._cost(model, tier, counters),
                calls,
                measured,
            )
        return total

    def _cost(
        self, model: object, tier: int, counters: Sequence[int]
    ) -> Decimal | None:
        # Every call of the group has the same non-zero counters, so a missing rate
        # for a non-zero sum leaves each call of the group unpriced.
        price = self.pricing.resolve(model)
        if price is None:
            return None
        long_context = price.long_context is not None and tier > self.thresholds.index(
            price.long_context.above_input_tokens
        )
        rates = call_rates(price, long_context=long_context)
        if rates is None:
            return None
        uncached, cache_read, cache_write, one_hour, visible, reasoning = counters
        return price_counters(
            rates,
            CallTokens(
                input=uncached + cache_read + cache_write + one_hour,
                cache_read=cache_read,
                cache_write=cache_write + one_hour,
                uncached_input=uncached,
                output=visible + reasoning,
                reasoning=reasoning,
                visible_output=visible,
                unattributed=0,
                cache_write_1h=one_hour,
            ),
        )

    def session(self, session_id: str) -> _Session | None:
        rows = self.execute(
            "SELECT COUNT(*), MAX(c.timestamp) FROM model_calls AS c "
            "JOIN conversations AS v ON v.id = c.conversation_id "
            "WHERE v.provider = ? AND v.external_id = ?",
            (PROVIDER, session_id),
        )
        if not rows or not rows[0][0]:
            return None
        start = len(self.thresholds) + 2
        total = self.total(f"v.external_id = ?{start}", (session_id,))
        return _Session(total, _stored_timestamp(rows[0][1]))

    def today(self, start: datetime, end: datetime) -> Total:
        first = len(self.thresholds) + 2
        return self.total(
            f"c.timestamp >= ?{first} AND c.timestamp < ?{first + 1}",
            (canonical_timestamp(start), canonical_timestamp(end)),
        )

    def known_keys(
        self, keys: Iterable[str], session_id: str | None
    ) -> dict[str, _StoredKey]:
        """Return, for each stored key, whether the session holds it and its owner."""
        pending = sorted(set(keys))
        known: dict[str, _StoredKey] = {}
        for start in range(0, len(pending), 500):
            chunk = pending[start : start + 500]
            marks = ",".join("?" * len(chunk))
            rows = self.execute(
                "SELECT c.dedup_key, v.provider = ? AND v.external_id = ?, "
                "c.timestamp, c.conversation_id "
                "FROM model_calls AS c JOIN conversations AS v "
                "ON v.id = c.conversation_id "
                f"WHERE c.dedup_key IN ({marks})",
                (PROVIDER, session_id, *chunk),
            )
            for key, member, timestamp, conversation in rows:
                position = _position(timestamp, conversation)
                stored = known.get(str(key))
                if stored is None:
                    known[str(key)] = _StoredKey(bool(member), position)
                else:
                    stored.in_session = stored.in_session or bool(member)
                    stored.owner = min(stored.owner, position)
        return known


@dataclass(slots=True)
class _StoredKey:
    in_session: bool
    # The leading fields of the ADR 0010 owner order of the stored copies.
    owner: tuple[bool, str, str]


def _position(timestamp: object, conversation: object) -> tuple[bool, str, str]:
    stamp = timestamp if isinstance(timestamp, str) else ""
    return (not stamp, stamp, str(conversation))


def _integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        # Only a corrupt database stores a NULL or non-integer counter.
        raise _DatabaseUnavailable
    return value


def _stored_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


# Transcript tail.


@dataclass(slots=True)
class _Tail:
    calls: list[_Call]
    # The transcript was read from its first byte.
    from_start: bool
    earliest: datetime | None
    # A response line in the read window was too long to read.
    lossy: bool = False


def _claude_projects(environ: Mapping[str, str]) -> set[str]:
    configured = environ.get("CLAUDE_CONFIG_DIR", "")
    homes = [item.strip() for item in configured.split(",") if item.strip()]
    if not homes:
        homes = ["~/.config/claude", "~/.claude"]
    projects: set[str] = set()
    for home in homes:
        try:
            expanded = os.path.expanduser(home)
            if os.path.isabs(expanded):
                projects.add(os.path.realpath(os.path.join(expanded, "projects")))
        except (RuntimeError, ValueError, OSError):
            continue
    return projects


class _MissingTranscript(Exception):
    """The transcript is at a valid location but has not been written yet."""


def _open_transcript(
    status: StatusInput, environ: Mapping[str, str]
) -> tuple[int, int] | None:
    """Open the session transcript only at its expected location, never a link.

    Raise ``_MissingTranscript`` when the validated file does not exist yet.
    """
    path, session_id = status.transcript_path, status.session_id
    if path is None or session_id is None:
        return None
    try:
        if not os.path.isabs(path) or os.path.basename(path) != f"{session_id}.jsonl":
            return None
        directory = os.path.realpath(os.path.dirname(path))
        if os.path.dirname(directory) not in _claude_projects(environ):
            return None
        target = os.path.join(directory, f"{session_id}.jsonl")
        try:
            mode = os.lstat(target).st_mode
        except FileNotFoundError:
            if os.path.isdir(directory):
                raise _MissingTranscript from None
            return None
        if stat.S_ISLNK(mode):
            return None
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_BINARY", 0)
        )
        descriptor = os.open(target, flags)
    except (OSError, ValueError, RuntimeError):
        return None
    try:
        info = os.fstat(descriptor)
    except OSError:
        os.close(descriptor)
        return None
    if not stat.S_ISREG(info.st_mode):
        os.close(descriptor)
        return None
    return descriptor, info.st_size


def _read_tail(descriptor: int, size: int) -> tuple[bytes, bool]:
    offset = max(0, size - MAX_TRANSCRIPT_TAIL_BYTES)
    chunks: list[bytes] = []
    remaining = size - offset
    os.lseek(descriptor, offset, os.SEEK_SET)
    while remaining > 0:
        chunk = os.read(descriptor, min(remaining, 1024 * 1024))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks), offset == 0


def _tail_lines(data: bytes, from_start: bool) -> tuple[list[bytes], bool]:
    """Return the response lines to parse and whether one was too long to read."""
    lines = data.split(b"\n")
    if not from_start:
        # The first line may begin before the read window.
        lines = lines[1:]
    usage = [line for line in lines if b'"usage"' in line]
    kept = [line for line in usage if len(line) <= MAX_TRANSCRIPT_LINE_BYTES]
    return kept, len(kept) != len(usage)


def _tail_events(lines: Iterable[bytes]) -> Iterator[dict[str, Any]]:
    for line in lines:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict):
            yield event


def read_transcript_tail(
    status: StatusInput, environ: Mapping[str, str]
) -> _Tail | None:
    """Return the responses in the end of the session transcript.

    Fragments of one response are selected exactly as the Claude adapter selects
    them. Only token counters, the model name used for pricing, the timestamp, and
    the deduplication digest are kept; the transcript content is discarded.
    """
    try:
        opened = _open_transcript(status, environ)
    except _MissingTranscript:
        return _Tail([], from_start=True, earliest=None)
    if opened is None:
        return None
    descriptor, size = opened
    try:
        data, from_start = _read_tail(descriptor, size)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    lines, lossy = _tail_lines(data, from_start)
    fragments: dict[str, tuple[_ResponseFragment, datetime | None]] = {}
    for index, event in enumerate(_tail_events(lines), 1):
        message = event.get("message")
        if event.get("type") != "assistant" or not isinstance(message, dict):
            continue
        fragment = _response_fragment(event, message, index)
        if fragment is None:
            continue
        key = _call_key(event, message, index)
        previous = fragments.get(key)
        if previous is None or fragment.rank > previous[0].rank:
            fragments[key] = (fragment, _timestamp(event.get("timestamp")))
    calls: list[_Call] = []
    for fragment, timestamp in fragments.values():
        for position, usage in enumerate(fragment.usages):
            tokens = usage.tokens
            calls.append(
                _Call(
                    timestamp=timestamp,
                    model=usage.model,
                    tokens={name: tokens[name] for name in _TOKEN_FIELDS},
                    cache_write_1h=usage.cache_write_1h,
                    dedup_key=_dedup_key(fragment.response, position),
                )
            )
    timestamps = [call.timestamp for call in calls if call.timestamp is not None]
    return _Tail(calls, from_start, min(timestamps, default=None), lossy)


# Assembly.


def compute_usage(
    status: StatusInput,
    database: str | None,
    *,
    now: datetime,
    zone: tzinfo,
    pricing: PriceTable,
    environ: Mapping[str, str],
) -> Usage:
    """Combine database totals with responses of the session not collected yet."""
    local_day = now.astimezone(zone).date()
    day_start = datetime.combine(local_day, time(), zone)
    day_end = datetime.combine(local_day + timedelta(days=1), time(), zone)
    tail = read_transcript_tail(status, environ)
    stored: _Session | None = None
    today: Total | None = None
    known: dict[str, _StoredKey] = {}
    path = None if database is None else sqlite_path(database)
    connection: sqlite3.Connection | None = None
    try:
        if path is not None:
            connection = _connect(path)
            aggregator = _Aggregator(connection, pricing)
            if status.session_id is not None:
                stored = aggregator.session(status.session_id)
            today = aggregator.today(day_start, day_end)
            if tail is not None:
                known = aggregator.known_keys(
                    (call.dedup_key for call in tail.calls if call.dedup_key),
                    status.session_id,
                )
    except _DatabaseUnavailable:
        stored, today, known = None, None, {}
    finally:
        if connection is not None:
            connection.close()

    usage = Usage(session=stored.total if stored is not None else None, today=today)
    if tail is None:
        if status.session_id is not None:
            # Responses of this session that are not collected yet are unknown.
            for total in (usage.session, usage.today):
                if total is not None:
                    total.complete = False
        return usage
    latest = stored.latest if stored is not None else None
    conversation = f"{PROVIDER}:{status.session_id}"
    # New responses count in both totals. A response stored in another
    # conversation counts there, unless this copy will own it once collected.
    fresh: list[_Call] = []
    owned: list[_Call] = []
    for call in tail.calls:
        if call.dedup_key is None:
            if call.timestamp is not None and (
                latest is None or call.timestamp > latest
            ):
                fresh.append(call)
            continue
        known_key = known.get(call.dedup_key)
        if known_key is None:
            fresh.append(call)
        elif not known_key.in_session and _tail_position(call, conversation) < (
            known_key.owner
        ):
            owned.append(call)
    overlaps = any(item.in_session for item in known.values()) or (
        latest is not None and tail.earliest is not None and tail.earliest <= latest
    )
    lost_before = not (tail.from_start or overlaps)
    session = usage.session if usage.session is not None else Total()
    session.complete = not lost_before and not tail.lossy
    for call in (*fresh, *owned):
        session.add(call, pricing)
    usage.session = session
    if today is not None:
        if tail.lossy or (
            lost_before and (tail.earliest is None or tail.earliest > day_start)
        ):
            # Unread responses of this session may belong to today.
            today.complete = False
        for call in fresh:
            if _within(call.timestamp, day_start, day_end):
                today.add(call, pricing)
        for call in owned:
            key = known[call.dedup_key or ""]
            was_today = _within(_stored_timestamp(key.owner[1]), day_start, day_end)
            if _within(call.timestamp, day_start, day_end):
                if not was_today:
                    today.add(call, pricing)
            elif was_today:
                # The stored copy counted today moves to another day once this copy
                # is collected; its share of today is unknown here.
                usage.today = None
                break
    return usage


def _within(value: datetime | None, start: datetime, end: datetime) -> bool:
    return value is not None and start <= value < end


def _tail_position(call: _Call, conversation: str) -> tuple[bool, str, str]:
    stamp = "" if call.timestamp is None else canonical_timestamp(call.timestamp)
    return (not stamp, stamp, conversation)


# Rendering.


def _compact(value: int, *, floor: bool = False) -> str:
    if value < 1_000:
        return str(value)
    for divisor, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if value >= divisor:
            if floor:
                # A lower bound is rounded down so that it never overstates.
                tenths = value * 10 // divisor
                if tenths < 1_000:
                    return f"{tenths // 10}.{tenths % 10}{suffix}"
                return f"{value // divisor}{suffix}"
            scaled = value / divisor
            return f"{scaled:.1f}{suffix}" if scaled < 100 else f"{scaled:.0f}{suffix}"
    return str(value)  # pragma: no cover - unreachable after the threshold check


def _money(total: Total | None, currency: str) -> str:
    if total is None or total.estimated_cost is None:
        return NOT_AVAILABLE
    cost = total.estimated_cost
    symbol = "$" if currency == "USD" else f"{currency} "
    if total.unpriced_calls or not total.complete:
        # A lower bound is rounded down so that it never overstates the estimate.
        return f"{LOWER_BOUND}{symbol}{cost.quantize(_CENT, ROUND_DOWN):,.2f}"
    if Decimal(0) < cost < _CENT:
        return f"<{symbol}0.01"
    return f"{symbol}{cost.quantize(_CENT, ROUND_HALF_EVEN):,.2f}"


class _Style:
    def __init__(self, color: bool) -> None:
        self.color = color

    def __call__(self, text: str, code: str) -> str:
        return f"{code}{text}{_RESET}" if self.color and text else text

    def label(self, text: str) -> str:
        return self(text, _DIM)

    def value(self, text: str) -> str:
        return self(text, _DIM) if text == NOT_AVAILABLE else text


def _tokens(total: Total | None) -> str:
    if total is None:
        return NOT_AVAILABLE
    if total.complete:
        return _compact(total.total_tokens)
    return LOWER_BOUND + _compact(total.total_tokens, floor=True)


def _reset_time(
    value: datetime, now: datetime, zone: tzinfo, *, show_date: bool = False
) -> str:
    local = value.astimezone(zone)
    clock = f"{local.hour:02d}:{local.minute:02d}"
    if local.date() == now.astimezone(zone).date():
        return clock
    if show_date:
        return f"{local.date().isoformat()} {clock}"
    return f"{_WEEKDAYS[local.weekday()]} {clock}"


def _quota_color(percent: float) -> str:
    if percent >= 80:
        return _RED
    return _YELLOW if percent >= 50 else _GREEN


def render(
    usage: Usage,
    status: StatusInput,
    *,
    segments: Sequence[str],
    now: datetime,
    zone: tzinfo,
    currency: str,
    color: bool,
) -> str:
    style = _Style(color)
    parts: list[str] = []
    for name in segments:
        if name == "session":
            parts.append(
                f"{style.label('session')} {style.value(_tokens(usage.session))}"
            )
        elif name == "today":
            parts.append(f"{style.label('today')} {style.value(_tokens(usage.today))}")
        elif name == "cache":
            rate = None if usage.session is None else usage.session.cache_rate
            value = NOT_AVAILABLE if rate is None else f"{rate * 100:.0f}%"
            parts.append(f"{style.label('cache')} {style.value(value)}")
        elif name == "cost":
            session = style.value(_money(usage.session, currency))
            today = style.value(_money(usage.today, currency))
            parts.append(
                f"{style.label('est.')} {style.label('session')} {session} "
                f"{style.label('today')} {today}"
            )
        elif name == "quota":
            for window in status.quotas:
                percent = f"{window.used_percent:.0f}%"
                text = (
                    f"{style.label(window.label)} "
                    f"{style(percent, _quota_color(window.used_percent))}"
                )
                if window.resets_at is not None:
                    reset = _reset_time(
                        window.resets_at, now, zone, show_date=window.label == "spend"
                    )
                    text += " " + style.label(f"({reset})")
                parts.append(text)
    return style.label(SEPARATOR).join(parts)


# Command line.


def parse_segments(value: str) -> tuple[str, ...]:
    names = tuple(item.strip() for item in value.split(","))
    if (
        not names
        or any(name not in SEGMENTS for name in names)
        or len(set(names)) != len(names)
    ):
        raise StatusLineError("invalid_format")
    return names


def resolve_zone(name: str | None, environ: Mapping[str, str] | None = None) -> tzinfo:
    if name is None or name == "local":
        return _local_zone(os.environ if environ is None else environ)
    if name.upper() == "UTC":
        return UTC
    from zoneinfo import ZoneInfo

    try:
        return ZoneInfo(name)
    except Exception as error:  # An unknown, invalid, or corrupt zone.
        raise StatusLineError("invalid_timezone") from error


def _local_zone(environ: Mapping[str, str]) -> tzinfo:
    """Return the system zone with its transition rules, not only today's offset."""
    from zoneinfo import ZoneInfo

    name = environ.get("TZ", "").removeprefix(":")
    try:
        if name and not os.path.isabs(name):
            return ZoneInfo(name)
        with open(name or "/etc/localtime", "rb") as file:
            return ZoneInfo.from_file(file)
    except Exception:  # Any unusable zone falls back to the current offset.
        zone = datetime.now().astimezone().tzinfo
        return zone if zone is not None else UTC


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cli-consumption statusline",
        description=(
            "Print one Claude Code status line from the JSON on stdin and the local "
            "database, without collecting. Costs are estimates at public API list "
            "prices, not billing data."
        ),
    )
    parser.add_argument(
        "--database",
        "-d",
        default=None,
        help=(
            "SQLite path or sqlite:/// URL. Defaults to "
            "$CLI_CONSUMPTION_DATABASE, then cli-consumption.sqlite."
        ),
    )
    parser.add_argument(
        "--record-quotas",
        action="store_true",
        help="Save supported quota observations in an existing local SQLite database.",
    )
    parser.add_argument(
        "--timezone",
        default="local",
        help="IANA timezone for 'today' and reset times (default: local).",
    )
    parser.add_argument(
        "--format",
        default=DEFAULT_FORMAT,
        help=(
            "Comma-separated segments to show, in order: "
            f"{', '.join(SEGMENTS)} (default: {DEFAULT_FORMAT})."
        ),
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI colors (also disabled by a non-empty NO_COLOR).",
    )
    return parser


_ERRORS = {
    "invalid_format": "Invalid --format: use comma-separated segments from "
    + ", ".join(SEGMENTS)
    + ", each at most once.",
    "invalid_timezone": "Invalid --timezone: use an IANA timezone name or 'local'.",
}


def main(
    argv: Sequence[str] | None = None,
    *,
    stdin: BinaryIO | None = None,
    stdout: Any = None,
    environ: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> int:
    environment = os.environ if environ is None else environ
    output = sys.stdout if stdout is None else stdout
    arguments = _parser().parse_args(argv)
    try:
        segments = parse_segments(arguments.format)
        zone = resolve_zone(arguments.timezone, environment)
    except StatusLineError as error:
        sys.stderr.write(_ERRORS[error.code] + "\n")
        return 2
    database = arguments.database or environment.get(
        "CLI_CONSUMPTION_DATABASE", "cli-consumption.sqlite"
    )
    color = not arguments.no_color and environment.get("NO_COLOR", "") == ""
    current = now or datetime.now(UTC)
    status = parse_status_input(
        read_stdin(sys.stdin.buffer if stdin is None else stdin),
        current,
        include_spend=arguments.record_quotas,
    )
    pricing = bundled_pricing()
    try:
        usage = compute_usage(
            status,
            database,
            now=current,
            zone=zone,
            pricing=pricing,
            environ=environment,
        )
    except Exception:  # a status line must render; details never leak
        usage = Usage()
    output.write(
        render(
            usage,
            status,
            segments=segments,
            now=current,
            zone=zone,
            currency=pricing.currency,
            color=color,
        )
        + "\n"
    )
    output.flush()
    if arguments.record_quotas and (path := sqlite_path(database)) is not None:
        try:
            if stat.S_ISREG(os.stat(path).st_mode):
                record_local_quotas(_file_uri(path, mode="rw"), status.quotas, current)
        except (OSError, ValueError):
            pass
    return 0
