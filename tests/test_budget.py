from __future__ import annotations

import io
import json
import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from fastapi.testclient import TestClient
from report_fixtures import CANARY, PATH_CANARY, _Builder, midnight_snapshot, tokens
from sqlalchemy import create_engine, event, func, insert, select, text, update
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.schema import CreateSchema, DropSchema
from typer.testing import CliRunner

from cli_consumption import budget, reporting_api, statusline, statusline_quota
from cli_consumption.adapters.codex import CodexAdapter
from cli_consumption.api import create_app
from cli_consumption.cli import app
from cli_consumption.exporting import export_csv
from cli_consumption.pricing import bundled_pricing
from cli_consumption.reporting import ReportFilters
from cli_consumption.schema import SchemaCompatibilityError, downgrade_database
from cli_consumption.snapshot_extraction import extract_snapshots
from cli_consumption.storage import (
    ModelCall,
    RateLimitSample,
    StatuslineQuotaObservation,
    create_database_engine,
    ingest_snapshot,
)
from cli_consumption.timestamps import canonical_timestamp
from cli_consumption.usage_report import UsageQueryError

PROJECT = f"private\u00a0project {CANARY}"
MODEL = f"private-model-{CANARY}"
NOW = datetime.fromisoformat("2026-03-29T10:00:00+00:00")
BASE_RULE = {"period": "day", "metric": "tokens", "warning": 100, "limit": 150}
BUDGET_URL = "/api/v1/reporting/budgets"
READ_VALUE = f"read-{CANARY}"
READ_HEADERS = {"Authorization": f"Bearer {READ_VALUE}"}
MACHINE = f"machine-{CANARY}"
CODEX_QUOTA = {
    "provider": "codex",
    "source_machine": MACHINE,
    "window": "primary",
    "window_minutes": 300,
    "max_age_seconds": 600,
    "warning": 75.125,
    "limit": 90.375,
}
CLAUDE_QUOTA = {
    "provider": "claude",
    "window": "5h",
    "max_age_seconds": 600,
    "warning": 75.125,
    "limit": 90.375,
}


def _config(path: Path, *rules: dict[str, Any], **options: Any) -> Path:
    path.write_text(
        json.dumps({"version": 1, "budgets": list(rules), **options}),
        encoding="utf-8",
    )
    return path


def _quota_config(
    path: Path, *rules: dict[str, Any], calendar: tuple[dict[str, Any], ...] = ()
) -> budget.BudgetConfig:
    _config(path, *calendar, quota={"version": 1, "rules": list(rules)})
    return budget.load_budgets(path, collector=True)


def _quota_sample(
    engine: Engine,
    name: str,
    *,
    machine: str = MACHINE,
    provider: str = "codex",
    window: str = "primary",
    minutes: int = 300,
    observed: datetime = NOW,
    reset: datetime = NOW + timedelta(hours=1),
    percent: float = 75.125,
) -> None:
    build = _Builder()
    conversation = build.conversation(
        provider,
        name,
        project=PROJECT,
        machine=machine,
        models=[],
        started_at=observed.isoformat(),
        ended_at=observed.isoformat(),
    )
    snapshot = build.snapshot(provider)
    snapshot.rate_limit_samples.append(
        {
            "conversation_id": conversation,
            "sequence": 1,
            "window": window,
            "window_minutes": minutes,
            "timestamp": canonical_timestamp(observed),
            "resets_at": canonical_timestamp(reset),
            "used_percent": percent,
            "rate_limit_reached_type": None,
            "spend_control_reached": None,
        }
    )
    ingest_snapshot(engine, snapshot)
    assert ingest_snapshot(engine, snapshot).written == 0


def _seed(
    database: Path | Engine,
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
    if isinstance(database, Engine):
        for snapshot in build.snapshots.values():
            ingest_snapshot(database, snapshot)
        return
    engine = create_database_engine(database)
    try:
        for snapshot in build.snapshots.values():
            ingest_snapshot(engine, snapshot)
    finally:
        engine.dispose()


@pytest.fixture(params=["sqlite", "postgresql"])
def budget_engine(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Engine]:
    if request.param == "sqlite":
        engine = create_database_engine(tmp_path / "budgets.sqlite")
        try:
            yield engine
        finally:
            engine.dispose()
        return

    url = os.environ.get("TEST_POSTGRESQL_URL")
    if url is None:
        pytest.skip("TEST_POSTGRESQL_URL is not configured")
    schema = f"budget_test_{uuid.uuid4().hex}"
    admin = create_engine(url)
    try:
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))
        try:
            engine = create_engine(
                make_url(url).update_query_dict({"options": f"-csearch_path={schema}"})
            )
            try:
                yield engine
            finally:
                engine.dispose()
        finally:
            with admin.begin() as connection:
                connection.execute(DropSchema(schema, cascade=True))
    finally:
        admin.dispose()


def _collector_summary(engine: Engine, config: budget.BudgetConfig) -> dict[str, str]:
    with TestClient(
        create_app(engine, read_token=READ_VALUE, budgets=config)
    ) as client:
        result = client.get(BUDGET_URL, headers=READ_HEADERS)
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    assert CANARY not in result.text
    assert result.json() == {
        "schema": "cli-consumption/budget-summary",
        "schema_version": 2,
        "calendar": result.json()["calendar"],
        "quota": result.json()["quota"],
        "notice": (
            "Budgets describe recorded usage. Estimated USD uses public API "
            "list prices, "
            "including API-equivalent estimates for subscriptions. "
            "Observed quota can include activity outside the collector. "
            "These figures cannot establish a bill, payment, balance or plan limit."
        ),
    }
    return result.json()


def _collector_status(engine: Engine, config: budget.BudgetConfig) -> str:
    return _collector_summary(engine, config)["calendar"]


def test_codex_quota_scope_thresholds_and_duplicates(
    budget_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    path = tmp_path / "budgets.json"
    config = _quota_config(path, CODEX_QUOTA)
    assert _collector_summary(budget_engine, config)["quota"] == "unavailable"
    _quota_sample(budget_engine, "other-machine", machine="elsewhere", percent=100)
    _quota_sample(budget_engine, "other-slot", window="secondary", percent=100)
    _quota_sample(budget_engine, "other-provider", provider="claude", percent=100)
    _quota_sample(
        budget_engine, "older", observed=NOW - timedelta(seconds=601), percent=100
    )
    _quota_sample(
        budget_engine, "future", observed=NOW + timedelta(seconds=1), percent=100
    )
    assert _collector_summary(budget_engine, config)["quota"] == "unavailable"

    at_freshness_boundary = NOW - timedelta(seconds=600)
    for name in ("observation", "duplicate"):
        _quota_sample(budget_engine, name, observed=at_freshness_boundary)
    summary = _collector_summary(budget_engine, config)
    assert (summary["calendar"], summary["quota"]) == ("disabled", "warning")

    missing = {**CODEX_QUOTA, "source_machine": "missing"}
    secondary = {**CODEX_QUOTA, "window": "secondary"}
    assert (
        _collector_summary(budget_engine, _quota_config(path, CODEX_QUOTA, missing))[
            "quota"
        ]
        == "warning"
    )
    assert (
        _collector_summary(
            budget_engine, _quota_config(path, CODEX_QUOTA, missing, secondary)
        )["quota"]
        == "exceeded"
    )

    _quota_sample(budget_engine, "limit", percent=90.375)
    assert _collector_summary(budget_engine, config)["quota"] == "exceeded"
    _quota_sample(budget_engine, "conflict", percent=90.376)
    assert _collector_summary(budget_engine, config)["quota"] == "unavailable"


@pytest.mark.parametrize(
    "newer",
    [
        "expired",
        "duration",
        "malformed",
        "noncanonical",
        "invalid-year",
        "invalid-second",
    ],
)
def test_visible_invalid_quota_supersedes_earlier_sample(
    budget_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    newer: str,
) -> None:
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    if newer == "noncanonical":
        monkeypatch.setattr(_FixedDateTime, "instant", NOW + timedelta(microseconds=1))
    config = _quota_config(tmp_path / "budgets.json", CODEX_QUOTA)
    _quota_sample(budget_engine, "prior", observed=NOW - timedelta(minutes=2))
    assert _collector_summary(budget_engine, config)["quota"] == "warning"
    latest = NOW if newer == "noncanonical" else NOW - timedelta(minutes=1)
    _quota_sample(
        budget_engine,
        "latest",
        observed=latest,
        reset=NOW if newer == "expired" else NOW + timedelta(hours=1),
        minutes=301 if newer == "duration" else 300,
    )
    corruptions = {
        "noncanonical": {"timestamp": NOW.isoformat().replace("+00:00", "Z")},
        "invalid-year": {
            "timestamp": "99999-03-29T09:59:00.000000+00:00",
            "resets_at": "99999-03-29T10:59:00.000000+00:00",
        },
        "invalid-second": {"timestamp": "2026-03-29T09:00:XX.000000+00:00"},
        "malformed": {"resets_at": f"invalid-{CANARY}"},
    }
    if changes := corruptions.get(newer):
        with budget_engine.begin() as writer:
            writer.execute(
                update(RateLimitSample)
                .where(RateLimitSample.timestamp == canonical_timestamp(latest))
                .values(**changes)
            )
    assert _collector_summary(budget_engine, config)["quota"] == "unavailable"


def test_codex_quota_selector_matches_stored_source_label(
    budget_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    label = f"{MACHINE}\x7f"
    _quota_sample(budget_engine, "alternate-label", machine=label)
    config = _quota_config(
        tmp_path / "budgets.json", {**CODEX_QUOTA, "source_machine": label}
    )
    assert _collector_summary(budget_engine, config)["quota"] == "warning"


def test_quota_rules_share_one_read_per_stream(
    budget_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    _quota_sample(budget_engine, "one-stream", observed=NOW - timedelta(seconds=1))
    config = _quota_config(
        tmp_path / "budgets.json",
        {**CODEX_QUOTA, "window_minutes": 301},
        {**CODEX_QUOTA, "warning": 80},
        CODEX_QUOTA,
    )
    read = budget._latest_quota_observation
    streams = []

    def observe(*args: Any, **kwargs: Any) -> Any:
        streams.append(args[1].window)
        return read(*args, **kwargs)

    monkeypatch.setattr(budget, "_latest_quota_observation", observe)
    assert _collector_summary(budget_engine, config)["quota"] == "warning"
    assert streams == ["primary"]


def test_codex_quota_scan_includes_stream_window_boundary(
    budget_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    boundary = NOW - timedelta(minutes=300)
    tick = timedelta(microseconds=1)
    _quota_sample(budget_engine, "too-old", observed=boundary - tick, reset=NOW - tick)
    _quota_sample(budget_engine, "on-boundary", observed=boundary, reset=NOW)
    config = _quota_config(
        tmp_path / "budgets.json",
        {**CODEX_QUOTA, "window_minutes": 60},
        {**CODEX_QUOTA, "max_age_seconds": 18_000},
    )
    budget_rows = budget._budget_rows
    timestamps: list[str] = []

    @contextmanager
    def record_rows(*args: Any, **kwargs: Any) -> Iterator[Iterator[Any]]:
        with budget_rows(*args, **kwargs) as rows:

            def observed_rows() -> Iterator[Any]:
                for row in rows:
                    timestamps.append(row["observed_at"])
                    yield row

            yield observed_rows()

    monkeypatch.setattr(budget, "_budget_rows", record_rows)
    assert _collector_summary(budget_engine, config)["quota"] == "unavailable"
    assert timestamps == [canonical_timestamp(boundary)]

    timestamps.clear()
    _quota_sample(
        budget_engine, "just-inside", observed=boundary + tick, reset=NOW + tick
    )
    assert _collector_summary(budget_engine, config)["quota"] == "warning"
    assert sorted(timestamps) == [
        canonical_timestamp(boundary),
        canonical_timestamp(boundary + tick),
    ]


def test_quota_sample_rejected_by_adapter_leaves_prior_visible(
    budget_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rollout_factory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    home = tmp_path / "codex"
    path = rollout_factory(home)
    with path.open("a", encoding="utf-8") as rollout:
        for observed, percent in ((NOW - timedelta(minutes=1), 75.125), (NOW, CANARY)):
            rollout.write(
                json.dumps(
                    {
                        "timestamp": observed.isoformat(),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "rate_limits": {
                                "account": CANARY,
                                "primary": {
                                    "window_minutes": 300,
                                    "used_percent": percent,
                                    "resets_at": int(
                                        (NOW + timedelta(hours=1)).timestamp()
                                    ),
                                },
                            },
                        },
                    }
                )
                + "\n"
            )
    snapshot = CodexAdapter().collect([(MACHINE, home)])
    assert len(snapshot.rate_limit_samples) == 1
    observed = datetime.fromisoformat(snapshot.rate_limit_samples[0]["timestamp"])
    assert observed == NOW - timedelta(minutes=1)
    assert CANARY not in json.dumps(snapshot.rate_limit_samples)
    ingest_snapshot(budget_engine, snapshot)
    config = _quota_config(tmp_path / "budgets.json", CODEX_QUOTA)
    assert _collector_summary(budget_engine, config)["quota"] == "warning"
    assert CANARY not in caplog.text


def test_claude_quota_requires_local_sqlite_recording_and_publication(
    budget_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    config_path = tmp_path / "budgets.json"
    week = {**CLAUDE_QUOTA, "window": "7d"}
    config = _quota_config(config_path, CLAUDE_QUOTA, week)
    _seed(budget_engine, [(NOW.isoformat(), MODEL, 150)], provider="claude")
    assert _collector_summary(budget_engine, config)["quota"] == "unavailable"

    reset = NOW + timedelta(hours=1)
    if budget_engine.dialect.name == "postgresql":
        # Even a manually seeded row in the PostgreSQL table cannot qualify.
        with budget_engine.begin() as writer:
            writer.execute(
                insert(StatuslineQuotaObservation).values(
                    minute=canonical_timestamp(NOW),
                    window="5h",
                    observed_at=canonical_timestamp(NOW),
                    used_percent=100.0,
                    resets_at=canonical_timestamp(reset),
                )
            )
        assert _collector_summary(budget_engine, config)["quota"] == "unavailable"
        return

    database = tmp_path / "budgets.sqlite"
    statusline_canary = f"statusline-only-{CANARY}"
    monkeypatch.setattr(statusline_quota, "_WRITE_BUDGET_SECONDS", 1.0)
    statusline_code = statusline.main(
        ["--database", str(database), "--record-quotas", "--format", "quota"],
        now=NOW,
        stdin=io.BytesIO(
            json.dumps(
                {
                    "session_id": statusline_canary,
                    "rate_limits": {
                        "five_hour": {
                            "used_percentage": 60.25,
                            "resets_at": int(reset.timestamp()),
                        },
                        "seven_day": {
                            "used_percentage": 90.375,
                            "resets_at": int(reset.timestamp()),
                        },
                        "spend_limit": {
                            "used_percentage": 100.0,
                            "resets_at": int(reset.timestamp()),
                        },
                    },
                }
            ).encode()
        ),
        stdout=io.StringIO(),
        environ={},
    )
    assert statusline_code == 0
    calendar = budget.load_budgets(_config(config_path, BASE_RULE))
    assert _collector_summary(budget_engine, calendar)["quota"] == "disabled"
    assert _collector_summary(budget_engine, config)["quota"] == "exceeded"
    assert statusline_canary.encode() not in database.read_bytes()
    assert (
        _collector_summary(budget_engine, _quota_config(config_path, CLAUDE_QUOTA))[
            "quota"
        ]
        == "ok"
    )
    higher_week = {**week, "warning": 95, "limit": 99}
    assert (
        _collector_summary(
            budget_engine, _quota_config(config_path, CLAUDE_QUOTA, higher_week)
        )["quota"]
        == "ok"
    )

    # Transfer the actual recording database through the existing snapshot path.
    imported = create_database_engine(tmp_path / "imported.sqlite")
    try:
        for snapshot in extract_snapshots(database):
            assert not snapshot.rate_limit_samples
            ingest_snapshot(imported, snapshot)
        assert _collector_summary(imported, config)["quota"] == "unavailable"
    finally:
        imported.dispose()
    assert CANARY not in caplog.text


@pytest.mark.parametrize(
    "change",
    [
        {"source_machine": ""},
        {"source_machine": f"{CANARY}\x00"},
        {"source_machine": None},
        {"window": "5h"},
        {"window_minutes": True},
        {"window_minutes": 527041},
        {"max_age_seconds": 0},
        {"max_age_seconds": 18001},
        {"warning": True},
        {"warning": float("nan")},
        {"warning": "75"},
        {"limit": 101},
        {"project": CANARY},
        {"provider": CANARY},
    ],
)
def test_quota_config_is_strict_and_errors_are_fixed(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    with pytest.raises(UsageQueryError, match=r"^budget_file_invalid$"):
        _quota_config(tmp_path / f"{CANARY}.json", {**CODEX_QUOTA, **change})


@pytest.mark.parametrize(
    "quota",
    [
        {"version": True, "rules": [CODEX_QUOTA]},
        {"version": 2, "rules": [CODEX_QUOTA]},
        {"version": 1, "rules": []},
        {"version": 1, "rules": [CODEX_QUOTA] * 33},
        {"version": 1, "rules": [{**CLAUDE_QUOTA, "window": "spend"}]},
        {"version": 1, "rules": [{**CLAUDE_QUOTA, "source_machine": MACHINE}]},
    ],
)
def test_quota_rule_family_requires_supported_version_and_scope(
    tmp_path: Path, quota: dict[str, Any]
) -> None:
    path = _config(tmp_path / "budgets.json", BASE_RULE, quota=quota)
    with pytest.raises(UsageQueryError, match=r"^budget_file_invalid$"):
        budget.load_budgets(path, collector=True)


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
        return cls.instant.astimezone(tz)

    instant = NOW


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
    tmp_path: Path,
    budget_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    timezone: str,
    now: str,
    expected: tuple[int, int, int],
) -> None:
    _seed(
        budget_engine,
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
    instant = datetime.fromisoformat(now)
    monkeypatch.setattr(_FixedDateTime, "instant", instant)
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    rules = [
        {**BASE_RULE, "period": period, "warning": count - 1, "limit": count}
        for period, count in zip(("day", "week", "month"), expected, strict=True)
    ]
    config = budget.load_budgets(
        _config(tmp_path / "budgets.json", *rules, timezone=timezone)
    )
    _, report = budget.check_budgets(budget_engine, config, as_of=instant)
    assert tuple(row["value"] for row in report["budgets"]) == expected
    for rule in rules:
        single_rule = budget.load_budgets(
            _config(tmp_path / "budgets.json", rule, timezone=timezone)
        )
        assert _collector_status(budget_engine, single_rule) == "exceeded"


@pytest.mark.parametrize("metric", list(budget.Metric))
def test_budget_sums_usage_on_each_side_of_midnight(
    budget_engine: Engine, metric: budget.Metric
) -> None:
    ingest_snapshot(budget_engine, midnight_snapshot(with_untimed=False))
    start, boundary, end = (
        datetime.fromisoformat(f"2026-08-{day}T00:00:00+00:00")
        for day in ("03", "04", "05")
    )
    rule = budget.BudgetRule(metric, budget.Period.DAY, 1, 2, ReportFilters())
    pricing = bundled_pricing()
    last_instant = timedelta(microseconds=1)
    with budget_engine.connect() as connection:
        before = budget._measure(
            connection, rule, start, boundary - last_instant, pricing
        )
        after = budget._measure(connection, rule, boundary, end - last_instant, pricing)
        whole = budget._measure(connection, rule, start, end - last_instant, pricing)
    assert before is not None and after is not None
    assert before + after == whole
    if metric is budget.Metric.TOKENS:
        assert (before, after) == (100, 240)
    else:
        assert 0 < before < after


def test_cost_budget_uses_exact_bundled_estimates_and_refuses_partial_total(
    tmp_path: Path,
    budget_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed(
        budget_engine,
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
    parsed = budget.load_budgets(config)
    status, report = budget.check_budgets(budget_engine, parsed, as_of=NOW)
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    assert _collector_status(budget_engine, parsed) == "exceeded"
    unpriced = budget.load_budgets(_config(config, cost))
    assert _collector_status(budget_engine, unpriced) == "unavailable"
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
    tmp_path: Path,
    budget_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    with_untimed: bool,
) -> None:
    calls: list[tuple[str | None, str, int]] = [(NOW.isoformat(), "gpt-5", 500)]
    if with_untimed:
        calls.append((None, "gpt-5", 200))
    _seed(budget_engine, calls)
    if not with_untimed:
        _seed(budget_engine, [(NOW.isoformat(), "gpt-5", 200)], provider="copilot")
    config = budget.load_budgets(_config(tmp_path / "budgets.json", BASE_RULE))
    status, report = budget.check_budgets(budget_engine, config, as_of=NOW)
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    assert _collector_status(budget_engine, config) == "unavailable"
    assert status is budget.Status.UNAVAILABLE
    assert report["budgets"][0]["value"] is None


def test_replica_ownership_precedes_budget_scope(
    tmp_path: Path, budget_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    ingest_snapshot(budget_engine, build.snapshot("claude"))
    parsed = budget.load_budgets(config)
    status, report = budget.check_budgets(budget_engine, parsed, as_of=NOW)
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    assert _collector_status(budget_engine, parsed) == "unavailable"
    assert (
        _collector_status(
            budget_engine,
            budget.load_budgets(_config(config, {**BASE_RULE, "project": "copy"})),
        )
        == "ok"
    )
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
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kind: str,
    code: str,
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
    monkeypatch.setenv("BUDGET_TEST_READ", READ_VALUE)
    result = runner.invoke(
        app,
        [
            "serve",
            "--read-token-env",
            "BUDGET_TEST_READ",
            "--budgets-config",
            str(config),
            "--database",
            str(database),
        ],
    )
    assert result.exit_code == 2, result.output
    assert "budget_config_invalid" in result.stderr
    assert CANARY not in result.output + caplog.text
    assert str(tmp_path) not in result.output + caplog.text
    assert not database.exists()


@pytest.mark.parametrize("configured", [True, False])
def test_serve_budget_file_is_explicit_and_loaded_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    config = _config(
        tmp_path / "budgets.json",
        {**BASE_RULE, "project": PROJECT},
        quota={"version": 1, "rules": [CODEX_QUOTA]},
    )
    with pytest.raises(UsageQueryError, match=r"^budget_file_invalid$"):
        budget.load_budgets(config)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BUDGET_TEST_READ", READ_VALUE)
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    _seed(tmp_path / "usage.sqlite", [(NOW.isoformat(), MODEL, 100)])

    def run(application: Any, **kwargs: Any) -> None:
        assert kwargs["access_log"] is False
        config.write_text(CANARY)
        with TestClient(application) as client:
            response = client.get(BUDGET_URL, headers=READ_HEADERS)
            assert response.status_code == 200
            assert response.json()["calendar"] == (
                "warning" if configured else "disabled"
            )
            assert response.json()["quota"] == (
                "unavailable" if configured else "disabled"
            )
            assert CANARY not in response.text

    monkeypatch.setattr("uvicorn.run", run)
    arguments = ["serve", "-d", "usage.sqlite", "--read-token-env", "BUDGET_TEST_READ"]
    if configured:
        arguments += ["--budgets-config", str(config)]
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0, result.exception
    assert CANARY not in result.output


@pytest.mark.parametrize(
    "access", ["none", "ingest", "read", "export", "front", "no-config"]
)
def test_serve_warns_when_budget_summary_has_no_read_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, access: str
) -> None:
    config = _config(tmp_path / f"{CANARY}.json", {**BASE_RULE, "project": PROJECT})
    arguments = ["serve", "-d", str(tmp_path / "usage.sqlite")]
    if access != "no-config":
        arguments += ["--budgets-config", str(config)]
    for scope, flag in (
        ("ingest", "--token-env"),
        ("read", "--read-token-env"),
        ("export", "--export-token-env"),
        ("layout", "--layout-token-env"),
        ("metrics", "--metrics-token-env"),
    ):
        variable = f"BUDGET_TEST_{scope.upper()}"
        monkeypatch.delenv(variable, raising=False)
        arguments += [flag, variable]
        if scope == access:
            monkeypatch.setenv(variable, f"{scope}-{CANARY}")
    if access == "front":
        arguments.append("--front")
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "cli_consumption.commands.server._serve_with_frontend",
        lambda *args, **kwargs: None,
    )
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0, result.output
    assert (
        "Warning: budget_summary_requires_read_token" in result.stderr.splitlines()
    ) == (access in {"none", "ingest"})
    assert CANARY not in result.output


@pytest.mark.parametrize("configured", [True, False])
def test_budget_summary_requires_credentials_even_on_localhost(
    tmp_path: Path, configured: bool
) -> None:
    config = budget.load_budgets(_config(tmp_path / "budgets.json", BASE_RULE))
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        with TestClient(
            create_app(engine, budgets=config if configured else None)
        ) as client:
            response = client.get(BUDGET_URL)
        assert response.status_code == 401
        assert response.json() == {"detail": "authentication_required"}
        assert response.headers["cache-control"] == "no-store"
    finally:
        engine.dispose()


def test_budget_summary_auth_and_omission(
    budget_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    _seed(budget_engine, [(NOW.isoformat(), "gpt-5", 150)])
    _quota_sample(budget_engine, "private-quota")
    budget_file = tmp_path / "CANARY_PRIVATE_BUDGET_CONFIG.json"
    config = _quota_config(budget_file, CODEX_QUOTA, calendar=(BASE_RULE,))
    tokens = {
        scope: f"{scope}-{CANARY}"
        for scope in ("ingest", "export", "metrics", "layout")
    }
    application = create_app(
        budget_engine,
        tokens["ingest"],
        read_token=READ_VALUE,
        export_token=tokens["export"],
        metrics_token=tokens["metrics"],
        layout_token=tokens["layout"],
        budgets=config,
    )
    export_headers = {"Authorization": f"Bearer {tokens['export']}"}
    with TestClient(application) as client:
        for token, status, code in (
            (f"unknown-{CANARY}", 401, "authentication_required"),
            *(
                (tokens[scope], 403, "authorization_denied")
                for scope in ("ingest", "metrics", "layout")
            ),
        ):
            response = client.get(
                BUDGET_URL, headers={"Authorization": f"Bearer {token}"}
            )
            assert response.status_code == status
            assert response.json() == {"detail": code}
            assert response.headers["cache-control"] == "no-store"

        response = client.get(BUDGET_URL, headers=READ_HEADERS)
        assert (response.json()["calendar"], response.json()["quota"]) == (
            "exceeded",
            "warning",
        )
        for private in (
            CANARY,
            MACHINE,
            "75.125",
            "90.375",
            canonical_timestamp(NOW),
            "primary",
            budget_file.name,
        ):
            assert private not in response.text
        assert (
            client.get(
                BUDGET_URL, params={"profile": "detailed"}, headers=export_headers
            ).json()["calendar"]
            == "exceeded"
        )

        # A request without an authorized detailed profile cannot run evaluation.
        def unexpected(*args: Any, **kwargs: Any) -> None:
            pytest.fail("unexpected budget evaluation")

        monkeypatch.setattr(budget, "_measure", unexpected)
        monkeypatch.setattr(budget, "_latest_quota_observation", unexpected)
        omitted = client.get(
            BUDGET_URL, params={"profile": "share-safe"}, headers=READ_HEADERS
        )
        assert omitted.status_code == 204
        assert not omitted.content
        assert omitted.headers["cache-control"] == "no-store"

        for query in (
            f"?profile={CANARY}",
            "?profile=share-safe&profile=detailed",
            f"?project={CANARY}",
        ):
            invalid = client.get(BUDGET_URL + query, headers=READ_HEADERS)
            assert invalid.status_code == 422
            assert invalid.json() == {"detail": "invalid_reporting_request"}
            assert invalid.headers["cache-control"] == "no-store"

        export_url = "/api/v1/reporting/export"
        denied = client.post(export_url, json={}, headers=READ_HEADERS)
        assert denied.status_code == 403
        assert denied.json() == {"detail": "authorization_denied"}
        for profile in ("detailed", "share-safe"):
            query = {
                "version": 1,
                "window": {
                    "since": "2026-03-29T00:00:00Z",
                    "until": "2026-03-30T00:00:00Z",
                },
                "filters": {},
                "profile": profile,
            }
            dashboard = client.post(
                "/api/v1/reporting/dashboard", json=query, headers=READ_HEADERS
            )
            export = client.post(export_url, json=query, headers=export_headers)
            assert dashboard.status_code == export.status_code == 200
            for response in (dashboard, export):
                assert "cli-consumption/budget-summary" not in response.text
                assert "Budgets describe recorded usage" not in response.text
                assert '"calendar":' not in response.text
                assert '"quota":' not in response.text
                assert "75.125" not in response.text
                assert budget_file.name not in response.text
            if profile == "share-safe":
                assert CANARY not in dashboard.text + export.text
    for path in export_csv(budget_engine, tmp_path / "csv"):
        assert path.stem not in {"rate_limit_samples", "statusline_quota_observations"}
        csv = path.read_text()
        assert "used_percent" not in csv
        assert "75.125" not in csv
        assert "budget-summary" not in csv
        assert "Budgets describe recorded usage" not in csv
        assert budget_file.name not in csv
    assert CANARY not in caplog.text
    assert budget_file.name not in caplog.text


def test_budget_summary_cache_expiration_and_access_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    clock = 100.0
    monkeypatch.setattr(reporting_api, "monotonic", lambda: clock)
    config = budget.load_budgets(_config(tmp_path / "budgets.json", BASE_RULE))
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        _seed(engine, [(NOW.isoformat(), MODEL, 100)])
        application = create_app(
            engine, f"ingest-{CANARY}", read_token=READ_VALUE, budgets=config
        )
        with TestClient(application) as client:
            first = client.get(BUDGET_URL, headers=READ_HEADERS)
            assert first.status_code == 200
            assert first.json()["calendar"] == "warning"
            with engine.begin() as writer:
                writer.execute(update(ModelCall).values(total_tokens=150))

            def unexpected_cache_lookup() -> float:
                pytest.fail("request reached the budget cache")

            with monkeypatch.context() as patch:
                patch.setattr(reporting_api, "monotonic", unexpected_cache_lookup)
                assert client.get(BUDGET_URL).status_code == 401
                assert (
                    client.get(
                        BUDGET_URL, headers={"Authorization": f"Bearer ingest-{CANARY}"}
                    ).status_code
                    == 403
                )
                omitted = client.get(
                    BUDGET_URL, params={"profile": "share-safe"}, headers=READ_HEADERS
                )
                assert omitted.status_code == 204
                assert not omitted.content

            clock += reporting_api.BUDGET_CACHE_SECONDS - 0.001
            cached = client.get(
                BUDGET_URL, params={"profile": "detailed"}, headers=READ_HEADERS
            )
            assert cached.status_code == 200
            assert cached.content == first.content
            assert cached.headers["cache-control"] == "no-store"
            assert CANARY not in cached.text

            clock = 100.0 + reporting_api.BUDGET_CACHE_SECONDS
            fresh = client.get(BUDGET_URL, headers=READ_HEADERS)
            assert fresh.status_code == 200
            assert fresh.json() == {**first.json(), "calendar": "exceeded"}
    finally:
        engine.dispose()


def test_budget_summary_does_not_cache_failed_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = budget.load_budgets(_config(tmp_path / "budgets.json", BASE_RULE))
    engine = create_database_engine(tmp_path / "usage.sqlite")
    calls = 0

    def evaluate(*args: Any, **kwargs: Any) -> tuple[budget.Status, None]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError(CANARY)
        return budget.Status.OK, None

    monkeypatch.setattr(reporting_api, "collector_budget_status", evaluate)
    try:
        application = create_app(engine, read_token=READ_VALUE, budgets=config)
        with TestClient(application, raise_server_exceptions=False) as client:
            failed = client.get(BUDGET_URL, headers=READ_HEADERS)
            assert failed.status_code >= 500
            assert CANARY not in failed.text
            recovered = client.get(BUDGET_URL, headers=READ_HEADERS)
            assert recovered.status_code == 200
            assert recovered.json()["calendar"] == "ok"
            assert calls == 2
    finally:
        engine.dispose()


def test_budget_summary_allows_one_concurrent_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = budget.load_budgets(_config(tmp_path / "budgets.json", BASE_RULE))
    engine = create_database_engine(tmp_path / "usage.sqlite")
    started, release = Event(), Event()

    def evaluate(*args: Any, **kwargs: Any) -> tuple[budget.Status, None]:
        assert not started.is_set()
        started.set()
        assert release.wait(timeout=5)
        return budget.Status.OK, None

    monkeypatch.setattr(reporting_api, "collector_budget_status", evaluate)
    try:
        application = create_app(engine, read_token=READ_VALUE, budgets=config)
        with TestClient(application) as client, ThreadPoolExecutor(1) as pool:
            refresh = pool.submit(client.get, BUDGET_URL, headers=READ_HEADERS)
            try:
                assert started.wait(timeout=5)
                response = client.get(BUDGET_URL, headers=READ_HEADERS)
                assert response.status_code == 503
                assert response.json() == {"detail": "reporting_busy"}
            finally:
                release.set()
            first = refresh.result(timeout=5)
            assert first.status_code == 200
            assert client.get(BUDGET_URL, headers=READ_HEADERS).content == first.content
    finally:
        engine.dispose()


def test_budget_summary_reads_one_snapshot(
    budget_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(budget_engine, [(NOW.isoformat(), MODEL, 100)])
    _quota_sample(budget_engine, "before-update")
    if budget_engine.dialect.name == "sqlite":
        with budget_engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    config = _quota_config(
        tmp_path / "budgets.json", CODEX_QUOTA, calendar=(BASE_RULE, BASE_RULE)
    )
    measure = budget._measure
    seen: list[Connection] = []

    def measure_during_write(connection: Connection, *args: Any) -> Any:
        value = measure(connection, *args)
        seen.append(connection)
        if len(seen) == 1:
            with budget_engine.begin() as writer:
                writer.execute(update(ModelCall).values(total_tokens=150))
                writer.execute(update(RateLimitSample).values(used_percent=100.0))
        return value

    monkeypatch.setattr(budget, "_measure", measure_during_write)
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    first = _collector_summary(budget_engine, config)
    assert (first["calendar"], first["quota"]) == ("warning", "warning")
    assert len(seen) == 2
    assert seen[0] is seen[1]
    next_summary = _collector_summary(budget_engine, config)
    assert (next_summary["calendar"], next_summary["quota"]) == ("exceeded", "exceeded")


def test_budget_summary_accepts_an_extra_database_index(
    budget_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = budget.load_budgets(_config(tmp_path / "budgets.json", BASE_RULE))
    _seed(budget_engine, [(NOW.isoformat(), MODEL, 100)])
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    with budget_engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE INDEX budget_test_timestamp ON model_calls (timestamp)"
        )

    assert _collector_status(budget_engine, config) == "warning"
    with pytest.raises(SchemaCompatibilityError):
        budget.check_budgets(budget_engine, config, as_of=NOW)


@pytest.mark.parametrize("budget_engine", ["postgresql"], indirect=True)
def test_postgresql_budget_summary_applies_one_deadline_to_all_rules(
    budget_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = budget.load_budgets(
        _config(tmp_path / "budgets.json", BASE_RULE, BASE_RULE)
    )
    _seed(budget_engine, [(NOW.isoformat(), MODEL, 100)])
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    monkeypatch.setattr(reporting_api, "REPORTING_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(reporting_api, "MAX_CONCURRENT_REPORTS", 1)
    measure = budget._measure
    timeouts = []

    def measure_with_slow_sql(connection: Connection, *args: Any) -> Any:
        timeout = connection.exec_driver_sql(
            "SELECT setting::integer FROM pg_settings WHERE name = 'statement_timeout'"
        ).scalar_one()
        timeouts.append(timeout)
        if len(timeouts) == 1:
            connection.exec_driver_sql("SELECT pg_sleep(0.6)")
        else:
            connection.exec_driver_sql("SELECT pg_sleep(2)")
        return measure(connection, *args)

    monkeypatch.setattr(budget, "_measure", measure_with_slow_sql)
    with TestClient(
        create_app(budget_engine, read_token=READ_VALUE, budgets=config)
    ) as client:
        response = client.get(BUDGET_URL, headers=READ_HEADERS)
        assert response.status_code == 503
        assert response.json() == {"detail": "reporting_timeout"}
        assert response.headers["cache-control"] == "no-store"
        assert len(timeouts) == 2
        assert 0 < timeouts[1] < timeouts[0] - 500

        monkeypatch.setattr(budget, "_measure", measure)
        retry = client.get(BUDGET_URL, headers=READ_HEADERS)
        assert retry.status_code == 200
        assert retry.json()["calendar"] == "warning"


@pytest.mark.parametrize("budget_engine", ["postgresql"], indirect=True)
def test_postgresql_budget_first_fetch_gets_remaining_time(
    budget_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = budget.load_budgets(_config(tmp_path / "budgets.json", BASE_RULE))
    monkeypatch.setattr(reporting_api, "REPORTING_TIMEOUT_SECONDS", 1.0)
    remaining = []

    def observe_statement(
        connection: Connection,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if statement.startswith("DECLARE budget_summary_rows"):
            # Simulate time spent by DECLARE before PostgreSQL can fetch a row.
            connection.exec_driver_sql("SELECT pg_sleep(0.6)")
        if statement.startswith("FETCH"):
            remaining.append(
                connection.exec_driver_sql(
                    "SELECT setting::integer FROM pg_settings "
                    "WHERE name = 'statement_timeout'"
                ).scalar_one()
            )

    def slow_rows(
        connection: Connection,
        _rule: budget.BudgetRule,
        _since: datetime,
        _now: datetime,
        _prices: Any,
        deadline: float,
    ) -> Any:
        with budget._budget_rows(
            connection, select(func.pg_sleep(2)), deadline
        ) as rows:
            return next(rows)

    event.listen(budget_engine, "before_cursor_execute", observe_statement)
    monkeypatch.setattr(budget, "_measure", slow_rows)
    with TestClient(
        create_app(budget_engine, read_token=READ_VALUE, budgets=config)
    ) as client:
        response = client.get(BUDGET_URL, headers=READ_HEADERS)
    assert response.status_code == 503
    assert response.json() == {"detail": "reporting_timeout"}
    assert len(remaining) == 1
    assert 0 < remaining[0] <= 400


def test_sqlite_budget_checks_deadline_before_next_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    monkeypatch.setattr(budget, "monotonic", lambda: now[0])
    source = func.json_each(json.dumps(list(range(2500)))).table_valued("value")
    engine = create_engine("sqlite://")
    try:
        with (
            engine.connect() as connection,
            budget._budget_rows(connection, select(source.c.value), 1.0) as rows,
        ):
            assert [next(rows)["value"] for _ in range(1000)] == list(range(1000))
            now[0] = 1.0
            with pytest.raises(TimeoutError):
                next(rows)
    finally:
        engine.dispose()


@pytest.mark.parametrize("family", ["calendar", "quota"])
def test_budget_summary_failure_is_fixed_and_private(
    budget_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    family: str,
) -> None:
    path = tmp_path / f"{CANARY}.json"
    if family == "quota":
        config = _quota_config(path, CODEX_QUOTA)
        measure = "_latest_quota_observation"
    else:
        config = budget.load_budgets(_config(path, BASE_RULE))
        measure = "_measure"

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(CANARY)

    monkeypatch.setattr(budget, measure, fail)
    with TestClient(
        create_app(budget_engine, read_token=READ_VALUE, budgets=config)
    ) as client:
        response = client.get(BUDGET_URL, headers=READ_HEADERS)
    assert response.status_code == 500
    assert response.json() == {"detail": "internal_server_error"}
    assert response.headers["cache-control"] == "no-store"
    assert CANARY not in response.text + caplog.text
    log = json.loads(caplog.records[-1].getMessage())
    assert log["route"] == BUDGET_URL
    assert log["code"] == "internal_server_error"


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
