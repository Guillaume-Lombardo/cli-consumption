"""Estimated cost in `report`, `report --json`, and the terminal table."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from report_fixtures import CANARY, PATH_CANARY, _Builder, seed_report_database, tokens
from sqlalchemy.engine import Engine
from typer.testing import CliRunner

from cli_consumption.cli import app
from cli_consumption.models import Snapshot
from cli_consumption.pricing import COST_NOTICE, bundled_pricing, load_pricing
from cli_consumption.storage import create_database_engine, ingest_snapshot
from cli_consumption.terminal_report import render_report
from cli_consumption.usage_report import (
    Breakdown,
    ReportView,
    UsageQuery,
    aggregate_usage,
)

runner = CliRunner()
PRICED_MODEL = "claude-opus-4-5-20251101"
UNKNOWN_MODEL = f"{CANARY}-model"


def _snapshots() -> list[Snapshot]:
    build = _Builder()
    claude = build.conversation(
        "claude",
        "priced",
        project=f"{CANARY}-project",
        machine=f"{CANARY}-machine",
        models=[PRICED_MODEL, UNKNOWN_MODEL],
        started_at="2026-11-02T09:00:00+00:00",
        ended_at="2026-11-02T10:00:00+00:00",
    )
    turn = build.turn(
        "claude", claude, "turn-1", started_at="2026-11-02T09:00:00+00:00"
    )
    # 1,000*5 + 2,000*0.5 + 2,000*6.25 + 1,000*10 + 400*25 + 100*25 = 41,000 / 1e6.
    build.call(
        "claude",
        claude,
        turn_id=turn,
        timestamp="2026-11-02T09:01:00+00:00",
        model=PRICED_MODEL,
        usage={
            **tokens(1_000, 2_000, 3_000, 400, 100),
            "cache_write_1h_input_tokens": 1_000,
        },
    )
    build.call(
        "claude",
        claude,
        turn_id=turn,
        timestamp="2026-11-02T09:02:00+00:00",
        model=UNKNOWN_MODEL,
        usage=tokens(1_000, visible=10),
    )
    codex = build.conversation(
        "codex",
        "reasoning",
        project="beta",
        machine="laptop",
        models=["gpt-6.2-sol"],
        started_at="2026-11-03T09:00:00+00:00",
        ended_at="2026-11-03T10:00:00+00:00",
    )
    # 10,000*2 + 90,000*0.1 + 5,000*10 = 79,000 / 1e6.
    build.call(
        "codex",
        codex,
        turn_id=None,
        timestamp="2026-11-03T09:01:00+00:00",
        model="gpt-6.2-sol",
        usage=tokens(10_000, 90_000, 0, 1_000, 4_000),
    )
    # A conversation-aggregate provider is never priced, even for a known model.
    copilot = build.conversation(
        "copilot",
        "aggregate",
        project="beta",
        machine="laptop",
        models=["gpt-5"],
        started_at="2026-11-04T09:00:00+00:00",
        ended_at="2026-11-04T10:00:00+00:00",
    )
    build.call(
        "copilot",
        copilot,
        turn_id=None,
        timestamp=None,
        model="gpt-5",
        usage=tokens(6_000, 0, 0, 700),
    )
    return [
        Snapshot.from_dict(snapshot.to_dict()) for snapshot in build.snapshots.values()
    ]


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_database_engine(tmp_path / "cost.sqlite")
    for snapshot in _snapshots():
        ingest_snapshot(engine, snapshot)
    yield engine
    engine.dispose()


def _rows(payload: dict[str, object]) -> dict[str, dict[str, object]]:
    rows = payload["rows"]
    assert isinstance(rows, list)
    return {str(row["period"]): row for row in rows}


def test_json_report_carries_per_period_estimates_currency_and_version(
    engine: Engine,
) -> None:
    payload = aggregate_usage(engine, UsageQuery()).to_dict()
    rows = _rows(payload)

    assert payload["pricing"] == {
        "currency": "USD",
        "version": bundled_pricing().version,
        "effective_date": bundled_pricing().effective_date.isoformat(),
        "override_version": None,
        "basis": "public API list prices, standard tier",
        "notice": COST_NOTICE,
    }
    assert "an estimate, not an invoice" in payload["pricing"]["notice"]
    assert rows["2026-11-02"]["estimated_cost"] == 0.041
    assert rows["2026-11-02"]["priced_calls"] == 1
    assert rows["2026-11-02"]["unpriced_calls"] == 1
    assert rows["2026-11-03"]["estimated_cost"] == 0.079
    assert rows["2026-11-03"]["unpriced_calls"] == 0
    # Non-additive semantics display as unavailable, never as zero.
    assert rows["2026-11-04"]["estimated_cost"] is None
    assert rows["2026-11-04"]["priced_calls"] == 0
    assert rows["2026-11-04"]["unpriced_calls"] == 1
    assert payload["totals"]["estimated_cost"] == 0.12
    assert payload["totals"]["priced_calls"] == 2
    assert payload["totals"]["unpriced_calls"] == 2


def test_model_breakdown_prices_each_model(engine: Engine) -> None:
    payload = aggregate_usage(engine, UsageQuery(breakdown=Breakdown.MODEL)).to_dict()
    items = {
        item["label"]: item for row in payload["rows"] for item in row["breakdown"]
    }

    assert items[PRICED_MODEL]["estimated_cost"] == 0.041
    assert items[UNKNOWN_MODEL]["estimated_cost"] is None
    assert items[UNKNOWN_MODEL]["unpriced_calls"] == 1
    assert items["gpt-5"]["estimated_cost"] is None


def test_session_view_prices_sessions(engine: Engine) -> None:
    payload = aggregate_usage(engine, UsageQuery(view=ReportView.SESSION)).to_dict()
    costs = [row["estimated_cost"] for row in payload["rows"]]

    assert costs == [0.041, 0.079, None]


def test_override_changes_estimates_and_is_reported(
    engine: Engine, tmp_path: Path
) -> None:
    path = tmp_path / "prices.json"
    path.write_text(
        json.dumps(
            {
                "schema": "cli-consumption/pricing-override",
                "schema_version": 1,
                "version": "team-1",
                "currency": "USD",
                "models": {
                    UNKNOWN_MODEL: {"rates": {"input": 1000, "output": 1000}},
                },
            }
        ),
        encoding="utf-8",
    )

    payload = aggregate_usage(engine, UsageQuery(pricing=load_pricing(path))).to_dict()
    rows = _rows(payload)

    assert payload["pricing"]["override_version"] == "team-1"
    assert rows["2026-11-02"]["estimated_cost"] == pytest.approx(0.041 + 1.01)
    assert rows["2026-11-02"]["unpriced_calls"] == 0


def test_terminal_report_shows_cost_column_and_estimate_notice(
    engine: Engine,
) -> None:
    text = render_report(aggregate_usage(engine, UsageQuery()), width=200)
    lines = text.splitlines()

    assert "Est. cost" in lines[1]
    assert any(line.startswith("2026-11-03") and "0.08" in line for line in lines)
    partial = next(line for line in lines if line.startswith("2026-11-02"))
    assert "0.04" in partial
    assert partial.rstrip().endswith("unpriced")
    aggregate = next(line for line in lines if line.startswith("2026-11-04"))
    assert "n/a" in aggregate
    assert "an estimate, not an invoice" in " ".join(text.split())
    assert f"pricing {bundled_pricing().version}" in text
    assert "unpriced: some calls have no list price" in " ".join(text.split())
    assert "Est. cost n/a" in " ".join(text.split())


def test_terminal_cost_formats_small_and_large_amounts(tmp_path: Path) -> None:
    build = _Builder()
    conversation = build.conversation(
        "codex",
        "sizes",
        project="p",
        machine="m",
        models=["gpt-5-nano", "gpt-5.5-pro"],
        started_at="2026-11-05T09:00:00+00:00",
        ended_at=None,
    )
    build.call(
        "codex",
        conversation,
        turn_id=None,
        timestamp="2026-11-05T09:00:00+00:00",
        model="gpt-5-nano",
        usage=tokens(10),
    )
    build.call(
        "codex",
        conversation,
        turn_id=None,
        timestamp="2026-11-06T09:00:00+00:00",
        model="gpt-5.5-pro",
        usage=tokens(visible=100_000_000),
    )
    engine = create_database_engine(tmp_path / "sizes.sqlite")
    try:
        for snapshot in build.snapshots.values():
            ingest_snapshot(engine, Snapshot.from_dict(snapshot.to_dict()))
        report = aggregate_usage(engine, UsageQuery())
    finally:
        engine.dispose()

    wide = render_report(report, width=200)
    narrow = render_report(report, width=60)

    assert "<0.01" in wide
    assert "18,000.00" in wide
    assert "18.0K" in narrow or "Est. cost" not in narrow.splitlines()[1]


def test_share_safe_report_keeps_estimates_without_private_labels(
    engine: Engine,
) -> None:
    payload = aggregate_usage(
        engine, UsageQuery(share_safe=True, breakdown=Breakdown.MODEL)
    ).to_dict()
    text = json.dumps(payload)

    assert payload["totals"]["estimated_cost"] == 0.12
    assert CANARY not in text
    assert PRICED_MODEL not in text


def test_existing_report_fixture_is_unpriced_not_zero(tmp_path: Path) -> None:
    engine = create_database_engine(tmp_path / "fixture.sqlite")
    try:
        seed_report_database(engine)
        payload = aggregate_usage(engine, UsageQuery()).to_dict()
    finally:
        engine.dispose()

    assert payload["totals"]["estimated_cost"] is None
    assert payload["totals"]["priced_calls"] == 0
    assert all(row["estimated_cost"] is None for row in payload["rows"])


# CLI ------------------------------------------------------------------------------


@pytest.fixture
def database(tmp_path: Path, engine: Engine) -> Path:
    return tmp_path / "cost.sqlite"


def test_report_command_prints_estimates(database: Path) -> None:
    result = runner.invoke(app, ["report", "--database", str(database), "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["totals"]["estimated_cost"] == 0.12
    assert "an estimate, not an invoice" in payload["pricing"]["notice"]

    text = runner.invoke(app, ["report", "--database", str(database)])
    assert text.exit_code == 0
    assert "an estimate, not an invoice" in " ".join(text.stdout.split())


def test_report_command_applies_pricing_override(
    database: Path, tmp_path: Path
) -> None:
    path = tmp_path / "prices.json"
    path.write_text(
        json.dumps(
            {
                "schema": "cli-consumption/pricing-override",
                "schema_version": 1,
                "version": "team-1",
                "currency": "USD",
                "models": {"gpt-5": {"rates": {"input": 1, "output": 1}}},
            }
        ),
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        ["report", "--database", str(database), "--pricing", str(path), "--json"],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["pricing"]["override_version"] == "team-1"
    # The aggregate provider stays unpriced even when its model has a price.
    assert _rows(payload)["2026-11-04"]["estimated_cost"] is None
    assert str(path) not in result.stdout


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (f'{{"secret": "{CANARY}"}}', "pricing_file_invalid"),
        (
            json.dumps(
                {
                    "schema": "cli-consumption/pricing-override",
                    "schema_version": 1,
                    "version": "v1",
                    "currency": "EUR",
                    "models": {},
                }
            ),
            "pricing_currency_mismatch",
        ),
        (" " * (256 * 1024 + 1), "pricing_file_too_large"),
        (None, "pricing_file_unreadable"),
    ],
)
@pytest.mark.parametrize("json_output", [True, False])
def test_report_command_rejects_bad_overrides_without_echo(
    database: Path,
    tmp_path: Path,
    content: str | None,
    code: str,
    json_output: bool,
) -> None:
    path = tmp_path / f"{CANARY}-prices.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    arguments = ["report", "--database", str(database), "--pricing", str(path)]
    if json_output:
        arguments.append("--json")

    result = runner.invoke(app, arguments)

    assert result.exit_code == 2
    assert CANARY not in result.output
    assert PATH_CANARY not in result.output
    assert str(path) not in result.output
    if json_output:
        assert json.loads(result.stdout) == {"error": {"code": code}}
    else:
        assert "pricing override" in result.output
