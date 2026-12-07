"""``cli-consumption statusline``: bounded stdin, read-only totals, no leakage.

The status line combines the local database with a bounded read of the current
session transcript. Its totals must equal what ``report`` shows once the same
transcript is collected, its stdin is untrusted, and nothing it reads may be
echoed or persisted unless quota recording is explicitly enabled.
"""

from __future__ import annotations

import gc
import io
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from report_fixtures import midnight_snapshot
from typer.testing import CliRunner

from cli_consumption import statusline
from cli_consumption.adapters.claude import ClaudeAdapter
from cli_consumption.adapters.registry import resolve_adapter_spec
from cli_consumption.cli import app
from cli_consumption.pricing import bundled_pricing
from cli_consumption.storage import create_database_engine, ingest_snapshot
from cli_consumption.usage_report import (
    ReportView,
    UsageQuery,
    aggregate_usage,
    report_filters,
)

NOW = datetime(2026, 12, 4, 15, 30, tzinfo=UTC)
SESSION = "5f1c0b9e-2c1a-4d7e-9a51-0c8a3b1d2e4f"
OTHER = "0a9d7c6b-1e2f-4a3b-8c7d-6e5f4a3b2c1d"
MODEL = "claude-sonnet-4-5"
CONTENT_CANARY = "statusline-content-canary-91c2"
PATH_CANARY = "/home/statusline-canary-user/secret-project"
STDIN_CANARY = "statusline-stdin-canary-5e7a"
FORBIDDEN_MODULES = ("sqlalchemy", "typer", "pydantic", "cli_consumption.cli")
# CPU budgets exclude scheduling delays and interpreter startup.
SUBPROCESS_BUDGET_MS = float(os.environ.get("STATUSLINE_BUDGET_MS", "250"))
IN_PROCESS_BUDGET_MS = float(os.environ.get("STATUSLINE_IN_PROCESS_BUDGET_MS", "60"))


# Synthetic transcripts.


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _turn(
    session: str,
    number: int,
    at: datetime,
    *,
    model: str = MODEL,
    streamed: bool = True,
    advisor: bool = False,
) -> list[dict[str, Any]]:
    """One prompt and its response, optionally streamed in two fragments."""
    prompt = {
        "type": "user",
        "sessionId": session,
        "uuid": f"{session}-prompt-{number}",
        "cwd": PATH_CANARY,
        "timestamp": _stamp(at),
        "message": {"role": "user", "content": CONTENT_CANARY},
    }
    usage: dict[str, Any] = {
        "input_tokens": 10 + number,
        "cache_read_input_tokens": 1_000 * number,
        "cache_creation_input_tokens": 200,
        "cache_creation": {"ephemeral_1h_input_tokens": 50},
        "output_tokens": 30 + number,
        "output_tokens_details": {"thinking_tokens": 5},
    }
    if advisor:
        usage["iterations"] = [
            {
                "type": "advisor_message",
                "model": "claude-opus-4-5",
                "input_tokens": 7,
                "output_tokens": 3,
            }
        ]

    def answer(stop: bool, scale: int) -> dict[str, Any]:
        fragment = json.loads(json.dumps(usage))
        fragment["output_tokens"] = usage["output_tokens"] // scale
        return {
            "type": "assistant",
            "sessionId": session,
            "uuid": f"{session}-answer-{number}-{scale}",
            "requestId": f"req-{session}-{number}",
            "cwd": PATH_CANARY,
            "timestamp": _stamp(at + timedelta(seconds=5)),
            "message": {
                "id": f"msg-{session}-{number}",
                "model": model,
                "stop_reason": "end_turn" if stop else None,
                "usage": fragment,
                "content": [
                    {"type": "text", "text": CONTENT_CANARY},
                    {"type": "tool_use", "id": f"tool-{number}", "name": "Bash"},
                ],
            },
        }

    events = [prompt]
    if streamed:
        events.append(answer(False, 2))
    events.append(answer(True, 1))
    return events


def _write(home: Path, session: str, events: list[Any]) -> Path:
    path = home / "projects" / "-srv-work" / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for event in events:
            handle.write(
                (event if isinstance(event, str) else json.dumps(event)) + "\n"
            )
    return path


def _turns(session: str, start: datetime, count: int, first: int = 1) -> list[Any]:
    events: list[Any] = []
    for number in range(first, first + count):
        events.extend(
            _turn(
                session, number, start + timedelta(minutes=number), advisor=number == 2
            )
        )
    return events


def _collect(home: Path, database: Path) -> None:
    engine = create_database_engine(str(database))
    try:
        ingest_snapshot(engine, ClaudeAdapter().collect([("local", home)]))
    finally:
        engine.dispose()


def _stdin(
    session: str | None = SESSION,
    transcript: Path | str | None = None,
    **extra: Any,
) -> bytes:
    document: dict[str, Any] = {
        "cwd": PATH_CANARY,
        "session_name": STDIN_CANARY,
        "model": {"id": STDIN_CANARY, "display_name": STDIN_CANARY},
        "workspace": {"current_dir": PATH_CANARY, "project_dir": PATH_CANARY},
        "version": "2.1.90",
        "cost": {"total_cost_usd": 987.65},
        "context_window": {"total_input_tokens": 424242, "total_output_tokens": 1},
        "pr": {"number": 7, "url": f"https://example.invalid/{STDIN_CANARY}"},
        **extra,
    }
    if session is not None:
        document["session_id"] = session
    if transcript is not None:
        document["transcript_path"] = str(transcript)
    return json.dumps(document).encode()


def _run(
    data: bytes,
    database: Path | str | None,
    home: Path,
    *arguments: str,
    environ: dict[str, str] | None = None,
    now: datetime = NOW,
) -> tuple[int, str]:
    output = io.StringIO()
    argv = ["--timezone", "UTC", *arguments]
    if database is not None:
        argv += ["--database", str(database)]
    code = statusline.main(
        argv,
        stdin=io.BytesIO(data),
        stdout=output,
        environ={"CLAUDE_CONFIG_DIR": str(home), **(environ or {})},
        now=now,
    )
    return code, output.getvalue()


def _usage(
    data: bytes, database: Path | None, home: Path, **kwargs: Any
) -> statusline.Usage:
    status = statusline.parse_status_input(data, NOW)
    return statusline.compute_usage(
        status,
        None if database is None else str(database),
        now=NOW,
        zone=UTC,
        pricing=bundled_pricing(),
        environ={"CLAUDE_CONFIG_DIR": str(home), **kwargs},
    )


def _report(database: Path, view: ReportView) -> dict[str | None, Any]:
    """Report rows by period, or by session start for the session view."""
    engine = create_database_engine(str(database))
    try:
        report = aggregate_usage(
            engine,
            UsageQuery(view=view, filters=report_filters(providers=["claude"])),
        )
    finally:
        engine.dispose()
    if view is ReportView.SESSION:
        return {
            row.session.started_at if row.session else None: row.metrics
            for row in report.rows
        }
    return {row.period: row.metrics for row in report.rows}


def _session(database: Path, session: str = SESSION) -> Any:
    import sqlite3

    with closing(sqlite3.connect(database)) as connection, connection:
        (started,) = connection.execute(
            "SELECT started_at FROM conversations WHERE id = ?", (f"claude:{session}",)
        ).fetchone()
    start = datetime.fromisoformat(started).replace(microsecond=0).isoformat()
    return _report(database, ReportView.SESSION)[start]


def _assert_matches(total: statusline.Total | None, metrics: Any) -> None:
    assert total is not None
    assert total.complete
    assert metrics.tokens is not None
    assert total.total_tokens == metrics.tokens.total
    assert total.input_tokens == metrics.tokens.input
    assert total.cache_read_tokens == metrics.tokens.cache_read
    assert total.estimated_cost == metrics.estimated_cost
    assert total.priced_calls == metrics.priced_calls


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "claude-home"
    (path / "projects").mkdir(parents=True)
    return path


def test_claude_semantics_are_additive() -> None:
    # Session and daily totals and costs rely on per-call additive counters.
    spec = resolve_adapter_spec("claude")
    assert spec is not None
    assert spec.token_semantics == "additive"  # noqa: S105 - not a secret


# Totals.


def test_collected_totals_equal_the_report(home: Path, tmp_path: Path) -> None:
    yesterday = NOW - timedelta(days=1)
    transcript = _write(home, SESSION, _turns(SESSION, yesterday, 3))
    _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=2), 4, first=4))
    _write(home, OTHER, _turns(OTHER, NOW - timedelta(hours=3), 2))
    database = tmp_path / "usage.sqlite"
    _collect(home, database)

    usage = _usage(_stdin(transcript=transcript), database, home)

    daily = _report(database, ReportView.DAILY)
    _assert_matches(usage.session, _session(database))
    _assert_matches(usage.today, daily[NOW.date().isoformat()])
    assert usage.session is not None and usage.session.cache_rate is not None


def test_statusline_period_totals_follow_calls_across_midnight(tmp_path: Path) -> None:
    database = tmp_path / "usage.sqlite"
    engine = create_database_engine(database)
    try:
        ingest_snapshot(engine, midnight_snapshot(with_untimed=False))
    finally:
        engine.dispose()
    start, boundary, end = (datetime(2026, 8, day, tzinfo=UTC) for day in (3, 4, 5))
    with closing(statusline._connect(str(database))) as connection:
        aggregator = statusline._Aggregator(connection, bundled_pricing())
        before = aggregator.today(start, boundary)
        after = aggregator.today(boundary, end)
        whole = aggregator.today(start, end)

    daily = _report(database, ReportView.DAILY)
    _assert_matches(before, daily[start.date().isoformat()])
    _assert_matches(after, daily[boundary.date().isoformat()])
    assert (before.total_tokens, after.total_tokens) == (100, 240)
    assert before.total_tokens + after.total_tokens == whole.total_tokens
    assert before.priced_calls + after.priced_calls == whole.priced_calls == 3
    assert before.cost + after.cost == whole.cost


def test_uncollected_responses_are_read_from_the_transcript_tail(
    home: Path, tmp_path: Path
) -> None:
    transcript = _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=5), 3))
    _write(home, OTHER, _turns(OTHER, NOW - timedelta(hours=4), 2))
    stale = tmp_path / "stale.sqlite"
    _collect(home, stale)
    # New responses after the last collection, including one still streaming.
    _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=1), 3, first=4))
    _write(home, SESSION, _turn(SESSION, 7, NOW - timedelta(minutes=5))[:2])
    fresh = tmp_path / "fresh.sqlite"
    _collect(home, fresh)

    usage = _usage(_stdin(transcript=transcript), stale, home)

    _assert_matches(usage.session, _session(fresh))
    _assert_matches(
        usage.today, _report(fresh, ReportView.DAILY)[NOW.date().isoformat()]
    )
    # The stale database alone shows less.
    assert usage.session is not None
    stale_tokens = _session(stale).tokens
    assert usage.session.total_tokens > stale_tokens.total


def test_resumed_session_counts_copied_responses_once(
    home: Path, tmp_path: Path
) -> None:
    original = _turns(OTHER, NOW - timedelta(hours=3), 3)
    _write(home, OTHER, original)
    copies = []
    for event in json.loads(json.dumps(original)):
        event["sessionId"] = SESSION
        copies.append(event)
    transcript = _write(home, SESSION, copies)
    _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=1), 2, first=10))
    database = tmp_path / "usage.sqlite"
    _collect(home, database)

    usage = _usage(_stdin(transcript=transcript), database, home)

    _assert_matches(usage.session, _session(database))
    _assert_matches(
        usage.today, _report(database, ReportView.DAILY)[NOW.date().isoformat()]
    )

    # Without the database the copies cannot be told apart and count as session use.
    alone = _usage(_stdin(transcript=transcript), None, home)
    assert alone.session is not None and alone.today is None
    assert usage.session is not None
    assert alone.session.total_tokens > usage.session.total_tokens


def test_fork_that_will_own_copied_responses_counts_them(
    home: Path, tmp_path: Path
) -> None:
    # The source sorts after this session, so the fork owns the copies (ADR 0010).
    source = "9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c6b"
    original = _turns(source, NOW - timedelta(hours=3), 3)
    _write(home, source, original)
    stale = tmp_path / "stale.sqlite"
    _collect(home, stale)
    # An earlier prompt gives the fork its own start in the session report.
    copies: list[Any] = _turn(SESSION, 0, NOW - timedelta(hours=4))[:1]
    for event in json.loads(json.dumps(original)):
        event["sessionId"] = SESSION
        copies.append(event)
    transcript = _write(home, SESSION, copies)
    _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=1), 2, first=10))
    fresh = tmp_path / "fresh.sqlite"
    _collect(home, fresh)

    usage = _usage(_stdin(transcript=transcript), stale, home)

    _assert_matches(usage.session, _session(fresh))
    _assert_matches(
        usage.today, _report(fresh, ReportView.DAILY)[NOW.date().isoformat()]
    )


def test_copy_that_moves_a_response_out_of_today_leaves_today_unknown(
    home: Path, tmp_path: Path
) -> None:
    source = "9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c6b"
    original = _turns(source, NOW - timedelta(hours=2), 2)
    _write(home, source, original)
    stale = tmp_path / "stale.sqlite"
    _collect(home, stale)
    # The copies carry earlier timestamps, from yesterday: they own the responses.
    copies: list[Any] = []
    for event in json.loads(json.dumps(original)):
        event["sessionId"] = SESSION
        moved = datetime.fromisoformat(event["timestamp"]) - timedelta(days=1)
        event["timestamp"] = _stamp(moved)
        copies.append(event)
    transcript = _write(home, SESSION, copies)
    fresh = tmp_path / "fresh.sqlite"
    _collect(home, fresh)

    usage = _usage(_stdin(transcript=transcript), stale, home)

    _assert_matches(usage.session, _session(fresh))
    assert usage.today is None
    code, line = _run(_stdin(transcript=transcript), stale, home, "--no-color")
    assert code == 0 and "today n/a" in line


def test_unreadable_transcript_makes_stored_totals_lower_bounds(
    home: Path, tmp_path: Path
) -> None:
    _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=1), 2))
    database = tmp_path / "usage.sqlite"
    _collect(home, database)
    usage = _usage(_stdin(transcript=_decoy(tmp_path)), database, home)
    assert usage.session is not None and not usage.session.complete
    assert usage.today is not None and not usage.today.complete
    code, line = _run(_stdin(transcript=_decoy(tmp_path)), database, home, "--no-color")
    assert code == 0 and "session >=" in line and "today >=" in line


def test_transcript_not_written_yet_is_an_empty_session(
    home: Path, tmp_path: Path
) -> None:
    _write(home, OTHER, _turns(OTHER, NOW - timedelta(hours=1), 2))
    database = tmp_path / "usage.sqlite"
    _collect(home, database)
    missing = home / "projects" / "-srv-work" / f"{SESSION}.jsonl"
    usage = _usage(_stdin(transcript=missing), database, home)
    assert usage.session is not None and usage.session.complete
    assert usage.session.total_tokens == 0
    assert usage.today is not None and usage.today.complete


def test_oversized_response_line_makes_the_totals_lower_bounds(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[Any] = _turns(SESSION, NOW - timedelta(hours=1), 2)
    big = _turn(SESSION, 3, NOW - timedelta(minutes=10), streamed=False)
    big[-1]["message"]["content"][0]["text"] = "x" * 20_000
    transcript = _write(home, SESSION, events + big)
    database = tmp_path / "usage.sqlite"
    _write(home, OTHER, _turns(OTHER, NOW - timedelta(hours=1), 1))
    _collect(home, database)
    monkeypatch.setattr(statusline, "MAX_TRANSCRIPT_LINE_BYTES", 10_000)
    usage = _usage(_stdin(transcript=transcript), None, home)
    assert usage.session is not None and not usage.session.complete
    usage = _usage(_stdin(transcript=transcript), database, home)
    assert usage.session is not None and not usage.session.complete
    assert usage.today is not None and not usage.today.complete


def test_database_reads_share_one_snapshot(home: Path, tmp_path: Path) -> None:
    _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=1), 1))
    database = tmp_path / "usage.sqlite"
    _collect(home, database)
    with closing(statusline._connect(str(database))) as connection:
        assert connection.in_transaction


def test_transcript_without_database_is_complete_from_its_first_byte(
    home: Path,
) -> None:
    transcript = _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=1), 2))
    usage = _usage(_stdin(transcript=transcript), None, home)
    assert usage.session is not None and usage.session.complete
    assert usage.today is None
    code, line = _run(_stdin(transcript=transcript), None, home, "--no-color")
    assert code == 0
    assert "session " in line and "today n/a" in line


def test_tail_beyond_the_budget_is_a_lower_bound(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=6), 30))
    monkeypatch.setattr(statusline, "MAX_TRANSCRIPT_TAIL_BYTES", 4_000)

    alone = _usage(_stdin(transcript=transcript), None, home)
    assert alone.session is not None and not alone.session.complete
    code, line = _run(_stdin(transcript=transcript), None, home, "--no-color")
    assert code == 0 and "session >=" in line

    # A collection overlapping the tail makes the total complete again.
    database = tmp_path / "usage.sqlite"
    _collect(home, database)
    _write(home, SESSION, _turns(SESSION, NOW - timedelta(minutes=30), 1, first=40))
    usage = _usage(_stdin(transcript=transcript), database, home)
    assert usage.session is not None and usage.session.complete
    assert usage.today is not None and usage.today.complete


def test_gap_before_today_keeps_today_complete(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = _write(home, SESSION, _turns(SESSION, NOW - timedelta(days=2), 1))
    database = tmp_path / "usage.sqlite"
    _collect(home, database)
    _write(home, SESSION, _turns(SESSION, NOW - timedelta(days=1), 40, first=2))
    _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=1), 1, first=60))
    monkeypatch.setattr(statusline, "MAX_TRANSCRIPT_TAIL_BYTES", 3_000)
    usage = _usage(_stdin(transcript=transcript), database, home)
    assert usage.session is not None and not usage.session.complete
    assert usage.today is not None and usage.today.complete


# Model, uncached, cache read, cache write, of which one hour, visible, reasoning,
# unattributed: tiers, missing rates, invalid counters, and an unknown model.
PRICING_CASES = [
    ("claude-haiku-5-5", 90_000, 20_000, 0, None, 10, 0, 0),
    ("claude-haiku-5-5", 50_000, 0, 0, None, 10, 0, 0),
    ("claude-sonnet-4-5", 150_000, 60_000, 0, None, 5, 0, 0),
    ("gpt-5", 100, 0, 50, None, 5, 0, 0),
    ("gpt-5", 100, 30, 0, None, 5, 2, 0),
    ("gpt-5.5", 300_000, 0, 0, None, 5, 0, 0),
    ("unknown-model", 10, 0, 0, None, 1, 0, 0),
    ("claude-haiku-5-5", 10, 0, 0, None, 1, 0, 3),
    ("claude-haiku-5-5", 0, 0, 0, None, 0, 0, 0),
    ("claude-haiku-5-5", 10, 0, 40, 50, 1, 0, 0),
    ("claude-haiku-5-5", 10, 0, 40, 40, 1, 0, 0),
    ("claude-haiku-5-5", 10, 5, 40, 0, 1, 1, 0),
]


def test_grouped_database_pricing_equals_the_report(home: Path, tmp_path: Path) -> None:
    import sqlite3

    transcript = _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=3), 14))
    database = tmp_path / "usage.sqlite"
    _collect(home, database)
    with closing(sqlite3.connect(database)) as connection, connection:
        ids = [
            row[0]
            for row in connection.execute(
                "SELECT id FROM model_calls ORDER BY sequence"
            )
        ]
        assert len(ids) > len(PRICING_CASES)
        for call_id, case in zip(ids, PRICING_CASES, strict=False):
            model, uncached, read, write, hour, visible, reasoning, extra = case
            connection.execute(
                "UPDATE model_calls SET model = ?, input_tokens = ?, "
                "cached_input_tokens = ?, cache_write_input_tokens = ?, "
                "uncached_input_tokens = ?, output_tokens = ?, "
                "reasoning_output_tokens = ?, visible_output_tokens = ?, "
                "unattributed_tokens = ?, total_tokens = ?, "
                "cache_write_1h_input_tokens = ? WHERE id = ?",
                (
                    model,
                    uncached + read + write,
                    read,
                    write,
                    uncached,
                    visible + reasoning,
                    reasoning,
                    visible,
                    extra,
                    uncached + read + write + visible + reasoning + extra,
                    hour,
                    call_id,
                ),
            )
        # Inconsistent input composition.
        connection.execute(
            "UPDATE model_calls SET input_tokens = input_tokens + 7, "
            "total_tokens = total_tokens + 7 WHERE id = ?",
            (ids[len(PRICING_CASES)],),
        )

    usage = _usage(_stdin(transcript=transcript), database, home)

    session = _session(database)
    today = _report(database, ReportView.DAILY)[NOW.date().isoformat()]
    _assert_matches(usage.session, session)
    _assert_matches(usage.today, today)
    assert usage.today is not None and usage.today.estimated_cost is not None
    # The report also counts the call without any token as unpriced.
    assert usage.today.unpriced_calls == today.unpriced_calls - 1 > 0
    assert usage.session is not None
    assert usage.session.unpriced_calls == session.unpriced_calls - 1


def test_costs_are_estimates_never_zero(home: Path, tmp_path: Path) -> None:
    events = _turns(SESSION, NOW - timedelta(hours=1), 1)
    events += _turn(SESSION, 5, NOW - timedelta(minutes=30), model="unknown-model-x")
    transcript = _write(home, SESSION, events)
    code, line = _run(_stdin(transcript=transcript), None, home, "--no-color")
    assert code == 0
    assert "est. session >=$0.0" in line and "today n/a" in line

    unknown = home / "projects" / "-srv-work" / f"{OTHER}.jsonl"
    _write(home, OTHER, _turn(OTHER, 1, NOW - timedelta(minutes=10), model="nope"))
    code, line = _run(_stdin(OTHER, unknown), None, home, "--no-color")
    assert "est. session n/a" in line
    assert "$0.00" not in line


def test_money_formatting() -> None:
    total = statusline.Total(cost=Decimal("0.004"), priced_calls=1)
    assert statusline._money(total, "USD") == "<$0.01"
    total = statusline.Total(cost=Decimal("1234.565"), priced_calls=1)
    assert statusline._money(total, "USD") == "$1,234.56"
    assert statusline._money(total, "EUR") == "EUR 1,234.56"
    assert statusline._money(statusline.Total(), "USD") == "n/a"
    assert statusline._compact(999) == "999"
    assert statusline._compact(12_345) == "12.3K"
    assert statusline._compact(123_456_789) == "123M"
    assert statusline._compact(4_200_000_000) == "4.2B"
    # Lower bounds never round up past the observed value.
    assert statusline._compact(1_299, floor=True) == "1.2K"
    assert statusline._compact(99_999, floor=True) == "99.9K"
    assert statusline._compact(123_999_999, floor=True) == "123M"


# Quota windows (display only).


def test_quota_windows_are_displayed_from_stdin_only(home: Path) -> None:
    rate_limits = {
        "five_hour": {
            "used_percentage": 23.5,
            "resets_at": int((NOW + timedelta(hours=2)).timestamp()),
        },
        "seven_day": {
            "used_percentage": 91,
            "resets_at": int((NOW + timedelta(days=3)).timestamp()),
        },
        "spend_limit": {"used_percentage": 50, "used_usd": 1, "limit_usd": 2},
    }
    code, line = _run(_stdin(rate_limits=rate_limits), None, home, "--no-color")
    assert code == 0
    assert line.endswith("5h 24% (17:30) · 7d 91% (Mon 15:30)\n")

    _, colored = _run(_stdin(rate_limits=rate_limits), None, home)
    assert "\x1b[32m24%\x1b[0m" in colored and "\x1b[31m91%\x1b[0m" in colored
    _, plain = _run(
        _stdin(rate_limits=rate_limits), None, home, environ={"NO_COLOR": "1"}
    )
    assert "\x1b" not in plain

    _, absent = _run(_stdin(), None, home, "--no-color")
    assert "5h" not in absent and "7d" not in absent


@pytest.mark.parametrize(
    ("window", "expected"),
    [
        ({"used_percentage": "50", "resets_at": 1}, None),
        ({"used_percentage": True}, None),
        ({"used_percentage": -1}, None),
        ({"used_percentage": 100.5}, None),
        ({"used_percentage": 1e400}, None),
        ({"used_percentage": 10**400}, None),
        ({"used_percentage": 40, "resets_at": 10**400}, "5h 40%"),
        ({"resets_at": 1}, None),
        ([], None),
        ({"used_percentage": 40, "resets_at": 1}, None),  # past reset: stale
        ({"used_percentage": 40}, "5h 40%"),
        ({"used_percentage": 40, "resets_at": "soon"}, "5h 40%"),
        ({"used_percentage": 40, "resets_at": 10**30}, "5h 40%"),
        ({"used_percentage": 40, "resets_at": 4_102_444_800}, "5h 40%"),
    ],
)
def test_malformed_quota_windows(
    home: Path, window: object, expected: str | None
) -> None:
    _, line = _run(_stdin(rate_limits={"five_hour": window}), None, home, "--no-color")
    if expected is None:
        assert "5h" not in line
    else:
        assert line.rstrip("\n").endswith(expected)


# Adversarial stdin.


def _deep(depth: int) -> bytes:
    return b'{"session_id":"x","a":' + b"[" * depth + b"]" * depth + b"}"


ADVERSARIAL_INPUTS = {
    "empty": b"",
    "whitespace": b"   \n",
    "huge": b'{"session_id":"' + b"a" * (statusline.MAX_STDIN_BYTES + 10) + b'"}',
    "huge-valid-padding": json.dumps(
        {"session_id": SESSION, "pad": "x" * statusline.MAX_STDIN_BYTES}
    ).encode(),
    "deep": _deep(100_000),
    "moderately-deep": _deep(statusline.MAX_STDIN_DEPTH + 1),
    "many-nodes": json.dumps({"session_id": SESSION, "a": [0] * 30_000}).encode(),
    "malformed": b'{"session_id": "' + STDIN_CANARY.encode() + b'"',
    "not-utf8": b'{"session_id": "\xff\xfe"}',
    "array": b"[1, 2, 3]",
    "string": json.dumps(STDIN_CANARY).encode(),
    "nan": b'{"session_id": "abc", "x": NaN}',
    "infinity": b'{"rate_limits": {"five_hour": {"used_percentage": Infinity}}}',
    "duplicate-keys": b'{"session_id": "abc", "session_id": "def"}',
    "wrong-types": json.dumps(
        {
            "session_id": 12,
            "transcript_path": ["x"],
            "rate_limits": "full",
            "cost": "lots",
        }
    ).encode(),
    "hostile-session-id": json.dumps(
        {
            "session_id": f"../../{STDIN_CANARY}\x1b[31m",
            "transcript_path": "/etc/passwd",
        }
    ).encode(),
    "nul-path": json.dumps(
        {"session_id": SESSION, "transcript_path": "/a\x00/b.jsonl"}
    ).encode(),
    "long-session-id": json.dumps({"session_id": "a" * 500}).encode(),
}


@pytest.mark.parametrize("name", ADVERSARIAL_INPUTS)
def test_adversarial_stdin_renders_a_safe_line(
    name: str, home: Path, tmp_path: Path
) -> None:
    database = tmp_path / "usage.sqlite"
    _write(home, OTHER, _turns(OTHER, NOW - timedelta(hours=1), 1))
    _collect(home, database)
    code, line = _run(ADVERSARIAL_INPUTS[name], database, home, "--no-color")
    assert code == 0
    assert line.count("\n") == 1 and line.endswith("\n")
    assert line.startswith("session n/a · today ")
    assert "today n/a" not in line
    assert STDIN_CANARY not in line and "\x1b" not in line


@pytest.mark.parametrize(
    "name", ["huge", "huge-valid-padding", "deep", "moderately-deep"]
)
def test_stdin_limits_skip_json_decoding(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_decode(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("stdin exceeded the size or nesting limit but reached the decoder")

    monkeypatch.setattr(statusline.json, "loads", unexpected_decode)
    assert statusline.parse_status_input(ADVERSARIAL_INPUTS[name], NOW) == (
        statusline.StatusInput()
    )


def test_stdin_nesting_limit_allows_quoted_markers_and_depth_boundary() -> None:
    pad = '\\"' + "[{" * statusline.MAX_STDIN_DEPTH + "\\"
    quoted_markers = json.dumps({"session_id": SESSION, "pad": pad}).encode()
    assert statusline.parse_status_input(quoted_markers, NOW).session_id == SESSION
    at_limit = _deep(statusline.MAX_STDIN_DEPTH - 1)
    assert statusline.parse_status_input(at_limit, NOW).session_id == "x"


@pytest.mark.parametrize(
    "name", ["huge", "huge-valid-padding", "deep", "moderately-deep", "many-nodes"]
)
def test_adversarial_json_stays_within_parse_budget(name: str) -> None:
    data = ADVERSARIAL_INPUTS[name]
    # Collect objects left by earlier tests before charging CPU time to the parser.
    gc.collect()
    started = time.thread_time()
    parsed = statusline.parse_status_input(data, NOW)
    parse_ms = (time.thread_time() - started) * 1000
    assert parsed == statusline.StatusInput()
    assert parse_ms < IN_PROCESS_BUDGET_MS


def test_reads_at_most_one_byte_over_the_limit() -> None:
    requested: list[int | None] = []

    class Stream(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            requested.append(size)
            return super().read(size)

    stream = Stream(b"x" * (statusline.MAX_STDIN_BYTES * 4))
    assert len(statusline.read_stdin(stream)) == statusline.MAX_STDIN_BYTES + 1
    assert requested == [statusline.MAX_STDIN_BYTES + 1]

    class Terminal(io.BytesIO):
        def isatty(self) -> bool:
            return True

    assert statusline.read_stdin(Terminal(b"{}")) == b""
    assert statusline.read_stdin(None) == b""


# Database and transcript access.


@pytest.mark.parametrize(
    "database",
    [
        "missing.sqlite",
        "directory",
        "garbage.sqlite",
        "postgresql+psycopg://user:secret@db.invalid/usage",
        "sqlite:///missing.sqlite?mode=rwc",
        "file:missing.sqlite",
        ":memory:",
    ],
)
def test_unusable_database_renders_without_totals(
    database: str, home: Path, tmp_path: Path
) -> None:
    (tmp_path / "directory").mkdir()
    (tmp_path / "garbage.sqlite").write_bytes(
        b"not a database " + STDIN_CANARY.encode()
    )
    target = (
        database if "://" in database or ":" in database else str(tmp_path / database)
    )
    before = sorted(path.name for path in tmp_path.iterdir())
    code, line = _run(_stdin(), target, home, "--no-color")
    assert code == 0
    assert line == (
        "session n/a · today n/a · cache n/a · est. session n/a today n/a\n"
    )
    assert sorted(path.name for path in tmp_path.iterdir()) == before


def test_database_from_environment_and_older_schema(home: Path, tmp_path: Path) -> None:
    database = tmp_path / "usage.sqlite"
    _write(home, OTHER, _turns(OTHER, NOW - timedelta(hours=1), 1))
    _collect(home, database)
    code, line = _run(
        _stdin(),
        None,
        home,
        "--no-color",
        environ={"CLI_CONSUMPTION_DATABASE": str(database)},
    )
    assert code == 0 and "today n/a" not in line

    import sqlite3

    legacy = tmp_path / "legacy.sqlite"
    with closing(sqlite3.connect(legacy)) as connection, connection:
        connection.execute("CREATE TABLE model_calls (id TEXT)")
    code, line = _run(_stdin(), legacy, home, "--no-color")
    assert code == 0 and "today n/a" in line


def test_database_is_never_written(home: Path, tmp_path: Path) -> None:
    transcript = _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=1), 2))
    database = tmp_path / "db" / "usage.sqlite"
    database.parent.mkdir()
    _collect(home, database)
    _write(home, SESSION, _turns(SESSION, NOW - timedelta(minutes=9), 1, first=9))
    content = database.read_bytes()
    listing = sorted(os.listdir(database.parent))
    rate_limits = {"five_hour": {"used_percentage": 12}}
    code, _ = _run(
        _stdin(transcript=transcript, rate_limits=rate_limits), database, home
    )
    assert code == 0
    assert database.read_bytes() == content
    assert sorted(os.listdir(database.parent)) == listing


def _decoy(tmp_path: Path, session: str = SESSION) -> Path:
    path = tmp_path / "elsewhere" / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(e) + "\n" for e in _turns(session, NOW, 3)), "utf-8"
    )
    return path


def test_transcript_outside_claude_projects_is_ignored(
    home: Path, tmp_path: Path
) -> None:
    decoy = _decoy(tmp_path)
    assert _usage(_stdin(transcript=decoy), None, home).session is None
    # Relative, renamed, and wrong-depth paths are refused too.
    inside = _write(home, SESSION, _turns(SESSION, NOW, 1))
    renamed = inside.with_name("other.jsonl")
    shutil.copy(inside, renamed)
    nested = home / "projects" / "a" / "b" / f"{SESSION}.jsonl"
    nested.parent.mkdir(parents=True)
    shutil.copy(inside, nested)
    for path in (renamed, nested, Path(os.path.relpath(inside))):
        assert _usage(_stdin(transcript=path), None, home).session is None
    assert _usage(_stdin(transcript=inside), None, home).session is not None
    # The default homes apply when CLAUDE_CONFIG_DIR is unset.
    assert statusline._claude_projects({}) == {
        os.path.realpath(os.path.expanduser("~/.claude/projects")),
        os.path.realpath(os.path.expanduser("~/.config/claude/projects")),
    }


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_symlinked_transcript_is_ignored(home: Path, tmp_path: Path) -> None:
    decoy = _decoy(tmp_path)
    link = home / "projects" / "-srv-work" / f"{SESSION}.jsonl"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(decoy)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert _usage(_stdin(transcript=link), None, home).session is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs unavailable")
def test_fifo_transcript_never_blocks(home: Path) -> None:
    fifo = home / "projects" / "-srv-work" / f"{SESSION}.jsonl"
    fifo.parent.mkdir(parents=True)
    os.mkfifo(fifo)
    result = subprocess.run(  # noqa: S603 - fixed interpreter and arguments
        _command("statusline", "--no-color", "-d", str(home / "missing.sqlite")),
        input=_stdin(transcript=fifo),
        capture_output=True,
        check=True,
        env=_environment(home),
        timeout=10,
    )
    assert result.stdout.startswith(b"session n/a")


def test_malformed_transcript_lines_are_skipped(home: Path) -> None:
    events: list[Any] = _turns(SESSION, NOW - timedelta(hours=1), 1)
    events += [
        '{"type": "assistant", "usage": ',
        json.dumps({"type": "assistant", "message": {"usage": "x"}, "usage": 1}),
        json.dumps(["usage"]),
        '{"usage": ' + "[" * 50_000 + "]" * 50_000 + "}",
        json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": -5}}}),
        json.dumps({"type": "assistant", "message": [], "usage": {}}),
    ]
    transcript = _write(home, SESSION, events)
    usage = _usage(_stdin(transcript=transcript), None, home)
    assert usage.session is not None
    other = _write(home, OTHER, _turns(OTHER, NOW - timedelta(hours=1), 1))
    reference = _usage(_stdin(OTHER, other), None, home)
    # The usage-free and negative records add no tokens.
    assert reference.session is not None
    assert usage.session.total_tokens == reference.session.total_tokens


# Output and command line.


def test_privacy_no_stdin_or_content_canary_in_output(
    home: Path, tmp_path: Path
) -> None:
    transcript = _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=1), 3))
    database = tmp_path / "usage.sqlite"
    _collect(home, database)
    rate_limits = {"five_hour": {"used_percentage": 5, "resets_at": STDIN_CANARY}}
    code, line = _run(
        _stdin(transcript=transcript, rate_limits=rate_limits), database, home
    )
    assert code == 0
    for canary in (STDIN_CANARY, CONTENT_CANARY, PATH_CANARY, SESSION, MODEL, "Bash"):
        assert canary not in line
    assert str(transcript) not in line and str(database) not in line
    # Claude Code's own figures on stdin are never echoed.
    assert "987" not in line and "424" not in line


def test_format_selects_and_orders_segments(home: Path) -> None:
    rate_limits = {"five_hour": {"used_percentage": 10}}
    code, line = _run(
        _stdin(rate_limits=rate_limits),
        None,
        home,
        "--no-color",
        "--format",
        "quota, today",
    )
    assert code == 0 and line == "5h 10% · today n/a\n"
    code, line = _run(_stdin(), None, home, "--no-color", "--format", "quota")
    assert code == 0 and line == "\n"


@pytest.mark.parametrize(
    "arguments",
    [
        ("--format", "session,bogus"),
        ("--format", "session,session"),
        ("--format", ""),
        ("--timezone", "Not/A_Zone"),
        ("--timezone", "../../etc/passwd"),
    ],
)
def test_invalid_options_exit_with_a_fixed_message(
    home: Path, arguments: tuple[str, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    code, line = _run(_stdin(), None, home, *arguments)
    assert code == 2 and line == ""
    error = capsys.readouterr().err
    assert error.startswith("Invalid --")
    assert STDIN_CANARY not in error


def test_timezone_selects_the_day_and_reset_clock(home: Path, tmp_path: Path) -> None:
    rate_limits = {
        "five_hour": {
            "used_percentage": 1,
            "resets_at": int((NOW + timedelta(hours=1)).timestamp()),
        }
    }
    output = io.StringIO()
    statusline.main(
        ["--timezone", "Europe/Paris", "--no-color", "--format", "quota"],
        stdin=io.BytesIO(_stdin(rate_limits=rate_limits)),
        stdout=output,
        environ={"CLAUDE_CONFIG_DIR": str(home)},
        now=NOW,
    )
    assert output.getvalue() == "5h 1% (17:30)\n"
    assert statusline.resolve_zone("local") is not None
    # The local zone keeps its transitions instead of today's offset only.
    paris = statusline.resolve_zone("local", {"TZ": ":Europe/Paris"})
    assert datetime(2026, 1, 15, tzinfo=paris).utcoffset() == timedelta(hours=1)
    assert datetime(2026, 7, 15, tzinfo=paris).utcoffset() == timedelta(hours=2)
    assert statusline.resolve_zone("local", {"TZ": "Nowhere/Zone"}) is not None
    truncated = tmp_path / "truncated"
    truncated.write_bytes(b"TZif2")
    assert statusline.resolve_zone("local", {"TZ": str(truncated)}) is not None
    paris_file = Path("/usr/share/zoneinfo/Europe/Paris")
    if paris_file.is_file():
        by_path = statusline.resolve_zone("local", {"TZ": f":{paris_file}"})
        assert datetime(2026, 7, 15, tzinfo=by_path).utcoffset() == timedelta(hours=2)
    assert statusline.resolve_zone("utc") is UTC


def test_unexpected_failure_still_renders(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*_: Any, **__: Any) -> None:
        raise RuntimeError(STDIN_CANARY)

    monkeypatch.setattr(statusline, "compute_usage", explode)
    code, line = _run(_stdin(), None, home, "--no-color", "--format", "session")
    assert code == 0 and line == "session n/a\n"


def test_typer_registration_and_help(home: Path, tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["--help"])
    assert "statusline" in result.output
    database = tmp_path / "usage.sqlite"
    _write(home, OTHER, _turns(OTHER, NOW - timedelta(hours=1), 1))
    _collect(home, database)
    result = runner.invoke(
        app,
        ["statusline", "--no-color", "--format", "today", "-d", str(database)],
        input=_stdin().decode(),
    )
    assert result.exit_code == 0
    assert result.output.startswith("today ")


# Launcher and latency.


def _command(*arguments: str) -> list[str]:
    return [sys.executable, "-m", "cli_consumption", *arguments]


def _environment(home: Path) -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"CLI_CONSUMPTION_DATABASE", "COVERAGE_PROCESS_START", "NO_COLOR"}
    }
    environment["CLAUDE_CONFIG_DIR"] = str(home)
    return environment


def test_launcher_keeps_other_commands(home: Path) -> None:
    result = subprocess.run(  # noqa: S603 - fixed interpreter and arguments
        _command("--version"),
        capture_output=True,
        text=True,
        check=False,
        env=_environment(home),
        timeout=60,
    )
    assert result.returncode == 0 and result.stdout.strip()


def test_statusline_imports_no_heavy_dependency(home: Path, tmp_path: Path) -> None:
    database = tmp_path / "usage.sqlite"
    transcript = _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=1), 2))
    _collect(home, database)
    probe = (
        "import sys\n"
        "from cli_consumption.launcher import main\n"
        "database = sys.argv[1]\n"
        "sys.argv = ['cli-consumption', 'statusline', '--no-color', '-d', database]\n"
        "try:\n"
        "    main()\n"
        "except SystemExit as exit:\n"
        "    assert exit.code == 0\n"
        f"loaded = [m for m in {FORBIDDEN_MODULES!r} if m in sys.modules]\n"
        "sys.stderr.write(repr(loaded))\n"
    )
    result = subprocess.run(  # noqa: S603 - fixed interpreter and arguments
        [sys.executable, "-c", probe, str(database)],
        input=_stdin(transcript=transcript),
        capture_output=True,
        check=False,
        env=_environment(home),
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr.decode().strip() == "[]"
    assert result.stdout.decode().startswith("session ")


def _large_fixture(home: Path, tmp_path: Path) -> tuple[Path, bytes]:
    """A realistic heavy day: 40 sessions, 4,000 calls, and a long transcript."""
    for index in range(40):
        session = f"{index:08d}-0000-4000-8000-000000000000"
        _write(home, session, _turns(session, NOW - timedelta(hours=10), 100))
    transcript = _write(home, SESSION, _turns(SESSION, NOW - timedelta(hours=12), 50))
    database = tmp_path / "usage.sqlite"
    _collect(home, database)
    # Uncollected responses and padding make the tail read its whole budget.
    padding = json.dumps({"type": "progress", "data": "p" * 4_000})
    events: list[Any] = []
    for number in range(100, 400):
        turn = _turn(SESSION, number, NOW - timedelta(minutes=400 - number))
        # Responses carry content too: the reader parses these lines in full.
        turn[-1]["message"]["content"][0]["text"] = CONTENT_CANARY * 200
        events.extend(turn)
        events.append(padding)
    _write(home, SESSION, events)
    assert transcript.stat().st_size > statusline.MAX_TRANSCRIPT_TAIL_BYTES
    rate_limits = {
        "five_hour": {
            "used_percentage": 42.0,
            "resets_at": (datetime.now(UTC) + timedelta(hours=1)).timestamp(),
        }
    }
    return database, _stdin(transcript=transcript, rate_limits=rate_limits)


def _median_ms(samples: list[float]) -> float:
    return statistics.median(samples) * 1000


@pytest.mark.parametrize("options", [(), ("--record-quotas",)])
def test_latency_budget(home: Path, tmp_path: Path, options: tuple[str, ...]) -> None:
    database, data = _large_fixture(home, tmp_path)
    usage = _usage(data, database, home)
    assert usage.session is not None and usage.today is not None
    assert usage.today.total_tokens > 0

    in_process = []
    current = datetime.now(UTC)
    for _ in range(7):
        started = time.thread_time()
        _run(data, database, home, *options, now=current)
        in_process.append(time.thread_time() - started)

    probe = (
        "import sys, time\n"
        "started = time.thread_time()\n"
        "from cli_consumption.launcher import main\n"
        "try:\n"
        "    main()\n"
        "finally:\n"
        "    print(time.thread_time() - started, file=sys.stderr)\n"
    )
    subprocesses = []
    for _ in range(7):
        result = subprocess.run(  # noqa: S603 - fixed interpreter and arguments
            [
                sys.executable,
                "-c",
                probe,
                "statusline",
                "-d",
                str(database),
                "--timezone",
                "UTC",
                *options,
            ],
            input=data,
            capture_output=True,
            check=False,
            env=_environment(home),
            timeout=60,
        )
        assert result.returncode == 0 and result.stdout.startswith(b"\x1b[2msession")
        subprocesses.append(float(result.stderr))
    # Reported with ``pytest -s`` to document the measured budget.
    print(
        f"statusline CPU time: in-process median {_median_ms(in_process):.1f} ms, "
        f"cold launcher median {_median_ms(subprocesses):.1f} ms"
    )
    if options:
        from cli_consumption.statusline_quota import QUOTA_TABLE

        with closing(statusline._connect(str(database))) as connection:
            assert (
                connection.execute(
                    f"SELECT count(*) FROM {QUOTA_TABLE}"  # noqa: S608
                ).fetchone()[0]
                >= 1
            )
    assert _median_ms(in_process) < IN_PROCESS_BUDGET_MS
    assert _median_ms(subprocesses) < SUBPROCESS_BUDGET_MS
