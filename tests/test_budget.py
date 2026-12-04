from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from report_fixtures import CANARY, PATH_CANARY, _Builder, tokens
from sqlalchemy import create_engine, event, func, select, text, update
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.schema import CreateSchema, DropSchema
from typer.testing import CliRunner

from cli_consumption import budget, reporting_api
from cli_consumption.api import create_app
from cli_consumption.cli import app
from cli_consumption.schema import SchemaCompatibilityError, downgrade_database
from cli_consumption.storage import ModelCall, create_database_engine, ingest_snapshot
from cli_consumption.usage_report import UsageQueryError

PROJECT = f"private\u00a0project {CANARY}"
MODEL = f"private-model-{CANARY}"
NOW = datetime.fromisoformat("2026-03-29T10:00:00+00:00")
BASE_RULE = {"period": "day", "metric": "tokens", "warning": 100, "limit": 150}
BUDGET_URL = "/api/v1/reporting/budgets"
READ_VALUE = f"read-{CANARY}"
READ_HEADERS = {"Authorization": f"Bearer {READ_VALUE}"}


def _config(path: Path, *rules: dict[str, Any], **options: Any) -> Path:
    path.write_text(
        json.dumps({"version": 1, "budgets": list(rules), **options}),
        encoding="utf-8",
    )
    return path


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


def _collector_status(engine: Engine, config: budget.BudgetConfig) -> str:
    with TestClient(
        create_app(engine, read_token=READ_VALUE, budgets=config)
    ) as client:
        result = client.get(BUDGET_URL, headers=READ_HEADERS)
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    assert CANARY not in result.text
    assert result.json() == {
        "schema": "cli-consumption/budget-summary",
        "schema_version": 1,
        "calendar": result.json()["calendar"],
        "notice": (
            "Budgets describe recorded usage. Estimated USD uses public API "
            "list prices, "
            "including API-equivalent estimates for subscriptions. "
            "These figures cannot establish a bill, payment, balance or plan limit."
        ),
    }
    return result.json()["calendar"]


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
    config = _config(tmp_path / "budgets.json", {**BASE_RULE, "project": PROJECT})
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
            assert CANARY not in response.text

    monkeypatch.setattr("uvicorn.run", run)
    arguments = ["serve", "-d", "usage.sqlite", "--read-token-env", "BUDGET_TEST_READ"]
    if configured:
        arguments += ["--budgets-config", str(config)]
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0, result.exception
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
    config = budget.load_budgets(_config(tmp_path / "budgets.json", BASE_RULE))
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

        assert (
            client.get(BUDGET_URL, headers=READ_HEADERS).json()["calendar"]
            == "exceeded"
        )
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
            if profile == "share-safe":
                assert CANARY not in dashboard.text + export.text
    assert CANARY not in caplog.text


def test_budget_summary_reads_one_snapshot(
    budget_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(budget_engine, [(NOW.isoformat(), MODEL, 100)])
    if budget_engine.dialect.name == "sqlite":
        with budget_engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    config = budget.load_budgets(
        _config(tmp_path / "budgets.json", BASE_RULE, BASE_RULE)
    )
    measure = budget._measure
    seen: list[Connection] = []

    def measure_during_write(connection: Connection, *args: Any) -> Any:
        value = measure(connection, *args)
        seen.append(connection)
        if len(seen) == 1:
            with budget_engine.begin() as writer:
                writer.execute(update(ModelCall).values(total_tokens=150))
        return value

    monkeypatch.setattr(budget, "_measure", measure_during_write)
    monkeypatch.setattr(budget, "datetime", _FixedDateTime)
    assert _collector_status(budget_engine, config) == "warning"
    assert len(seen) == 2
    assert seen[0] is seen[1]
    assert _collector_status(budget_engine, config) == "exceeded"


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


def test_budget_summary_failure_is_fixed_and_private(
    budget_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = budget.load_budgets(_config(tmp_path / f"{CANARY}.json", BASE_RULE))

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(CANARY)

    monkeypatch.setattr(budget, "_measure", fail)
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
