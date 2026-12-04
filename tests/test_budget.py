from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from report_fixtures import CANARY, PATH_CANARY, _Builder, tokens
from sqlalchemy import create_engine, text, update
from typer.testing import CliRunner

from cli_consumption import budget
from cli_consumption.cli import app
from cli_consumption.schema import downgrade_database
from cli_consumption.storage import ModelCall, create_database_engine, ingest_snapshot
from cli_consumption.usage_report import UsageQueryError

PROJECT = f"private\u00a0project {CANARY}"
MODEL = f"private-model-{CANARY}"
NOW = datetime.fromisoformat("2026-03-29T10:00:00+00:00")
BASE_RULE = {"period": "day", "metric": "tokens", "warning": 100, "limit": 150}


def _config(path: Path, *rules: dict[str, Any], **options: Any) -> Path:
    path.write_text(
        json.dumps({"version": 1, "budgets": list(rules), **options}),
        encoding="utf-8",
    )
    return path


def _seed(
    path: Path,
    calls: list[tuple[str | None, str, int]],
    *,
    provider: str = "codex",
) -> None:
    build = _Builder()
    dates = sorted(timestamp for timestamp, _, _ in calls if timestamp is not None)
    conversation = build.conversation(
        provider,
        provider,
        project=PROJECT,
        machine=f"machine-{CANARY}",
        models=sorted({model for _, model, _ in calls}),
        started_at=dates[0] if dates else None,
        ended_at=dates[-1] if dates else None,
    )
    for timestamp, model, count in calls:
        build.call(
            provider,
            conversation,
            turn_id=None,
            timestamp=timestamp,
            model=model,
            usage=tokens(count),
        )
    engine = create_database_engine(path)
    try:
        for snapshot in build.snapshots.values():
            ingest_snapshot(engine, snapshot)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("count", "expected_status", "expected_code"),
    [
        (99, "ok", 0),
        (100, "warning", 10),
        (149, "warning", 10),
        (150, "exceeded", 11),
        (0, "unavailable", 0),
    ],
)
def test_budget_cli_thresholds_and_privacy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    expected_status: str,
    expected_code: int,
) -> None:
    config = _config(
        tmp_path / f"{CANARY}-config.json",
        {**BASE_RULE, "provider": "codex", "project": PROJECT, "model": MODEL},
    )
    database = tmp_path / f"{CANARY}.sqlite"
    _seed(database, [(NOW.isoformat(), MODEL, count)])
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    runner = CliRunner()
    arguments = [
        "budget",
        "check",
        "--config",
        str(config),
        "--database",
        str(database),
    ]
    for flags in ([], ["--json"], ["--share-safe"], ["--share-safe", "--json"]):
        result = runner.invoke(app, [*arguments, *flags])
        assert result.exit_code == expected_code, result.output
        assert result.stderr == ""
        assert CANARY not in result.output
        assert PATH_CANARY not in result.output
        assert str(tmp_path) not in result.output
        assert "codex" not in result.output
        if "--json" not in flags:
            label = "n/d" if expected_status == "unavailable" else expected_status
            assert result.stdout.splitlines()[0] == f"Budget check: {label}"
            if "--share-safe" in flags:
                assert len(result.stdout.splitlines()) == 2
            continue
        envelope = {
            "schema": "cli-consumption/budget-check",
            "schema_version": 1,
            "share_safe": "--share-safe" in flags,
            "status": expected_status,
            "notice": budget.NOTICE,
        }
        if "--share-safe" not in flags:
            envelope["budgets"] = [
                {
                    "rule": 1,
                    "metric": "tokens",
                    "period": "day",
                    "start_date": "2026-03-29",
                    "end_date_exclusive": "2026-03-30",
                    "value": count or None,
                    "warning": 100,
                    "limit": 150,
                    "status": expected_status,
                }
            ]
        assert json.loads(result.stdout) == envelope


class _FixedDateTime(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return NOW.astimezone(tz)


@pytest.mark.parametrize(
    ("timezone", "now", "expected"),
    [
        ("Europe/Paris", "2026-03-29T22:00:00+00:00", (64, 64, 124)),
        ("UTC", "2026-03-29T22:00:00+00:00", (96, 120, 124)),
        ("Europe/Paris", "2026-10-25T22:59:59+00:00", (28, 30, 31)),
        ("Europe/Paris", "2026-10-25T23:00:00+00:00", (32, 32, 63)),
    ],
)
def test_calendar_windows(
    tmp_path: Path, timezone: str, now: str, expected: tuple[int, int, int]
) -> None:
    database = tmp_path / "calendar.sqlite"
    _seed(
        database,
        [
            ("2026-03-01T00:00:00+00:00", MODEL, 4),
            ("2026-03-28T22:59:59.999999+00:00", MODEL, 8),
            ("2026-03-28T23:00:00+00:00", MODEL, 16),
            ("2026-03-29T21:59:59.999999+00:00", MODEL, 32),
            ("2026-03-29T22:00:00+00:00", MODEL, 64),
            ("2026-03-29T22:00:00.000001+00:00", MODEL, 128),
            ("2026-10-01T00:00:00+00:00", MODEL, 1),
            ("2026-10-24T21:59:59.999999+00:00", MODEL, 2),
            ("2026-10-24T22:00:00+00:00", MODEL, 4),
            ("2026-10-25T00:30:00+00:00", MODEL, 8),
            ("2026-10-25T01:30:00+00:00", MODEL, 16),
            ("2026-10-25T23:00:00+00:00", MODEL, 32),
        ],
    )
    config = _config(
        tmp_path / "budgets.json",
        *({**BASE_RULE, "period": period} for period in ("day", "week", "month")),
        timezone=timezone,
    )
    engine = create_database_engine(database)
    try:
        _, report = budget.check_budgets(
            engine, budget.load_budgets(config), as_of=datetime.fromisoformat(now)
        )
    finally:
        engine.dispose()
    assert tuple(row["value"] for row in report["budgets"]) == expected


def test_cost_budget_uses_exact_bundled_estimates_and_refuses_partial_total(
    tmp_path: Path,
) -> None:
    database = tmp_path / "cost.sqlite"
    _seed(
        database,
        [
            (NOW.isoformat(), "gpt-5", 800_000),
            (NOW.isoformat(), MODEL, 10),
        ],
    )
    cost = {
        "period": "week",
        "metric": "estimated_cost_usd",
        "warning": "0.5",
        "limit": "1",
    }
    config = _config(
        tmp_path / "budgets.json",
        cost,
        {**cost, "model": "gpt-5"},
        {**cost, "model": MODEL},
        {**cost, "model": "gpt-5", "warning": "1", "limit": "1.000001"},
        {**BASE_RULE, "provider": "claude-code"},
    )
    engine = create_database_engine(database)
    try:
        status, report = budget.check_budgets(
            engine, budget.load_budgets(config), as_of=NOW
        )
    finally:
        engine.dispose()
    assert status is budget.Status.EXCEEDED
    assert [row["status"] for row in report["budgets"]] == [
        "unavailable",
        "exceeded",
        "unavailable",
        "warning",
        "unavailable",
    ]
    assert [row["value"] for row in report["budgets"]] == [
        None,
        "1.00",
        None,
        "1.00",
        None,
    ]
    assert report["pricing"] == {
        "currency": "USD",
        "version": budget.bundled_pricing().version,
    }
    assert CANARY not in json.dumps(report)
    terminal = budget.render_budgets(report)
    assert "estimated cost (USD): n/d" in terminal
    assert "estimated cost (USD): 1.00" in terminal
    assert "Pricing version" in terminal
    assert CANARY not in terminal


@pytest.mark.parametrize("with_untimed", [True, False])
def test_unmeasured_calls_never_produce_a_partial_token_alert(
    tmp_path: Path, with_untimed: bool
) -> None:
    database = tmp_path / "partial.sqlite"
    calls: list[tuple[str | None, str, int]] = [(NOW.isoformat(), "gpt-5", 500)]
    if with_untimed:
        calls.append((None, "gpt-5", 200))
    _seed(database, calls)
    if not with_untimed:
        _seed(database, [(NOW.isoformat(), "gpt-5", 200)], provider="copilot")
    config = _config(tmp_path / "budgets.json", BASE_RULE)
    engine = create_database_engine(database)
    try:
        status, report = budget.check_budgets(
            engine, budget.load_budgets(config), as_of=NOW
        )
    finally:
        engine.dispose()
    assert status is budget.Status.UNAVAILABLE
    assert report["budgets"][0]["value"] is None


def test_replica_ownership_precedes_budget_scope(tmp_path: Path) -> None:
    build = _Builder()
    earlier = "2026-03-28T23:59:59+00:00"
    for project, when in (("owner", earlier), ("copy", NOW.isoformat())):
        conversation = build.conversation(
            "claude",
            project,
            project=project,
            machine=f"machine-{project}",
            models=[MODEL],
            started_at=when,
            ended_at=when,
        )
        build.call(
            "claude",
            conversation,
            turn_id=None,
            timestamp=when,
            model=MODEL,
            usage=tokens(500),
        )
        build.snapshot("claude").model_calls[-1]["dedup_key"] = "a" * 64
    build.call(
        "claude",
        conversation,
        turn_id=None,
        timestamp=NOW.isoformat(),
        model=MODEL,
        usage=tokens(40),
    )
    config = _config(
        tmp_path / "budgets.json",
        BASE_RULE,
        {**BASE_RULE, "project": "copy", "provider": "claude-code", "model": MODEL},
        {**BASE_RULE, "project": "owner"},
    )
    engine = create_database_engine(tmp_path / "replicas.sqlite")
    try:
        ingest_snapshot(engine, build.snapshot("claude"))
        status, report = budget.check_budgets(
            engine, budget.load_budgets(config), as_of=NOW
        )
    finally:
        engine.dispose()
    assert status is budget.Status.UNAVAILABLE
    assert [row["value"] for row in report["budgets"]] == [40, 40, None]


@pytest.mark.parametrize(
    "change",
    [
        {"version": True},
        {"version": 2},
        {"timezone": f"/{CANARY}"},
        {"budgets": []},
        {"budgets": [BASE_RULE] * 33},
        {"budgets": [{**BASE_RULE, "warning": 150}]},
        {"budgets": [{**BASE_RULE, "warning": False}]},
        {"budgets": [{**BASE_RULE, "warning": float("nan")}]},
        {"budgets": [{**BASE_RULE, "limit": 10**13}]},
        {"budgets": [{**BASE_RULE, "period": CANARY}]},
        {"budgets": [{**BASE_RULE, "metric": CANARY}]},
        {"budgets": [{**BASE_RULE, "provider": CANARY}]},
        {"budgets": [{**BASE_RULE, "model": CANARY + chr(27)}]},
        {"budgets": [{**BASE_RULE, "project": CANARY + chr(0x7F)}]},
        {"budgets": [{**BASE_RULE, "project": CANARY + chr(0x85)}]},
        {"budgets": [{**BASE_RULE, "project": CANARY + chr(0xD800)}]},
        {"budgets": [{**BASE_RULE, "project": None}]},
        {"budgets": [{**BASE_RULE, "unexpected": CANARY}]},
        {"budgets": [{**BASE_RULE, "metric": "estimated_cost_usd", "warning": "1e-2"}]},
    ],
)
def test_budget_schema_rejects_bad_values(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    path = tmp_path / "budgets.json"
    path.write_text(json.dumps({"version": 1, "budgets": [BASE_RULE], **change}))
    with pytest.raises(UsageQueryError, match=r"^budget_file_invalid$"):
        budget.load_budgets(path)


@pytest.mark.parametrize(
    ("kind", "code"),
    [
        ("malformed", "budget_file_invalid"),
        ("duplicate", "budget_file_invalid"),
        ("deep", "budget_file_invalid"),
        ("encoding", "budget_file_invalid"),
        ("oversized", "budget_file_too_large"),
        ("symlink", "budget_file_unreadable"),
        ("fifo", "budget_file_unreadable"),
        ("missing", "budget_file_unreadable"),
    ],
)
def test_budget_file_errors_are_bounded_and_private(
    tmp_path: Path, kind: str, code: str
) -> None:
    config = tmp_path / f"{CANARY}.json"
    if kind == "malformed":
        config.write_text(CANARY)
    elif kind == "duplicate":
        config.write_text('{"version":1,"version":1,"budgets":[]}')
    elif kind == "deep":
        config.write_text("[" * 1500 + "]" * 1500)
    elif kind == "encoding":
        config.write_bytes(b"\xff")
    elif kind == "oversized":
        config.write_text(CANARY.ljust(budget.MAX_CONFIG_BYTES + 1))
    elif kind == "symlink":
        config.symlink_to(_config(tmp_path / "target.json", BASE_RULE))
    elif kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFO unavailable")
        os.mkfifo(config)
    database = tmp_path / "missing.sqlite"
    args = ["budget", "check", "--config", str(config), "--database", str(database)]
    runner = CliRunner()
    for flags in ([], ["--json"]):
        result = runner.invoke(app, [*args, *flags])
        assert result.exit_code == 2
        if flags:
            assert json.loads(result.stdout) == {"error": {"code": code}}
            assert result.stderr == ""
        else:
            assert result.stdout == ""
            assert "budget file" in result.stderr
        assert CANARY not in result.output
        assert str(tmp_path) not in result.output
    assert not database.exists()


def test_missing_budget_database_is_not_created(tmp_path: Path) -> None:
    config = _config(tmp_path / "budgets.json", BASE_RULE)
    database = tmp_path / f"{CANARY}.sqlite"
    result = CliRunner().invoke(
        app,
        [
            "budget",
            "check",
            "--config",
            str(config),
            "--database",
            str(database),
            "--json",
        ],
    )
    assert result.exit_code == 2
    assert json.loads(result.stdout) == {"error": {"code": "database_not_found"}}
    assert CANARY not in result.output
    assert not database.exists()


def test_budget_reads_current_schema_on_read_only_connection(tmp_path: Path) -> None:
    config = _config(tmp_path / "budgets.json", BASE_RULE)
    database = tmp_path / "usage.sqlite"
    _seed(database, [(NOW.isoformat(), MODEL, 100)])
    engine = create_engine(f"sqlite:///file:{database.as_posix()}?mode=ro&uri=true")
    try:
        status, _ = budget.check_budgets(engine, budget.load_budgets(config), as_of=NOW)
    finally:
        engine.dispose()
    assert status is budget.Status.WARNING


def test_budget_does_not_upgrade_old_database(tmp_path: Path) -> None:
    config = _config(tmp_path / "budgets.json", BASE_RULE)
    database = tmp_path / "usage.sqlite"
    _seed(database, [(NOW.isoformat(), MODEL, 100)])
    engine = create_database_engine(database)
    try:
        downgrade_database(engine, "0011")
        result = CliRunner().invoke(
            app,
            [
                "budget",
                "check",
                "--config",
                str(config),
                "--database",
                str(database),
                "--json",
            ],
        )
        with engine.connect() as connection:
            revision = connection.scalar(
                text("SELECT version_num FROM alembic_version")
            )
    finally:
        engine.dispose()
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout) == {"error": {"code": "database_unavailable"}}
    assert revision == "0011"


@pytest.mark.parametrize(
    ("counter", "rule"),
    [
        ("total_tokens", BASE_RULE),
        (
            "input_tokens",
            {
                "metric": "estimated_cost_usd",
                "period": "day",
                "warning": "0.5",
                "limit": "1",
            },
        ),
    ],
)
@pytest.mark.parametrize("corrupt_sequence", [1, 2])
def test_invalid_stored_counters_have_fixed_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    counter: str,
    rule: dict[str, Any],
    corrupt_sequence: int,
) -> None:
    config = _config(tmp_path / "budgets.json", rule)
    database = tmp_path / "usage.sqlite"
    _seed(database, [(NOW.isoformat(), "gpt-5", 0)] * 2)
    engine = create_database_engine(database)
    try:
        with engine.begin() as connection:
            connection.execute(
                update(ModelCall)
                .where(ModelCall.sequence == corrupt_sequence)
                .values({counter: CANARY})
            )
    finally:
        engine.dispose()
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    result = CliRunner().invoke(
        app,
        [
            "budget",
            "check",
            "--config",
            str(config),
            "--database",
            str(database),
            "--json",
        ],
    )
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout) == {"error": {"code": "database_unavailable"}}
    assert CANARY not in result.output
