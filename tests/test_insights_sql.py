"""SQL insights equal the dataset reference on fixtures and random stores."""

from __future__ import annotations

import json
import tracemalloc
from collections.abc import Iterator
from datetime import datetime
from decimal import ROUND_HALF_EVEN
from pathlib import Path
from typing import Any

import pytest
from insights_fixtures import (
    INSIGHTS_CROSSCHECK_CASES,
    INSIGHTS_CROSSCHECK_FIXTURE,
    seed_insights_database,
)
from insights_random import random_queries, reference_routing, seed_random_database
from report_fixtures import midnight_snapshot
from sqlalchemy.engine import Engine
from storage_helpers import postgresql_engine

from cli_consumption import dashboard as dashboard_module
from cli_consumption import insights_report
from cli_consumption.dashboard import build_dashboard_dataset
from cli_consumption.insights_report import (
    COST_QUANTUM,
    HIGH_PRESSURE,
    InsightsQuery,
    RoutingQuery,
    aggregate_insights,
    compute_insights,
    simulate_routing,
)
from cli_consumption.pricing import bundled_pricing
from cli_consumption.reporting import ExportWindow, ReportFilters
from cli_consumption.storage import create_database_engine, ingest_snapshot

RANDOM_SEEDS = range(24)


@pytest.fixture(params=["sqlite", "postgresql"])
def make_engine(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    """Yield a factory of empty engines on the requested dialect."""
    if request.param == "sqlite":
        engines: list[Engine] = []

        def sqlite(name: str) -> Engine:
            engine = create_database_engine(tmp_path / f"{name}.sqlite")
            engines.append(engine)
            return engine

        yield sqlite
        for engine in engines:
            engine.dispose()
        return
    with postgresql_engine() as shared:
        used: list[bool] = []

        def postgresql(_name: str) -> Engine:
            # One schema per test; each test seeds a single store.
            assert not used, "one PostgreSQL store per test"
            used.append(True)
            return shared

        yield postgresql


def _reference(
    engine: Engine,
    window: ExportWindow,
    filters: ReportFilters,
    share_safe: bool,
) -> dict[str, Any]:
    dataset = build_dashboard_dataset(
        engine, share_safe=share_safe, window=window, filters=filters
    )
    return compute_insights(dataset)


def _aggregated(
    engine: Engine,
    window: ExportWindow,
    filters: ReportFilters,
    share_safe: bool,
) -> dict[str, Any]:
    query = InsightsQuery(window=window, filters=filters, share_safe=share_safe)
    indicators = aggregate_insights(engine, query).indicators
    indicators.pop(
        "tool_outcomes", None
    )  # This metric is omitted from offline datasets.
    return indicators


def test_sql_insights_match_the_crosscheck_fixture(make_engine: Any) -> None:
    """Every cross-checked case (also checked against TypeScript) is reproduced."""
    engine = make_engine("crosscheck")
    seed_insights_database(engine)
    expected = {
        case["name"]: case["expected"]
        for case in json.loads(INSIGHTS_CROSSCHECK_FIXTURE.read_text("utf-8"))["cases"]
    }
    for name, since, until, filters, share_safe in INSIGHTS_CROSSCHECK_CASES:
        window = ExportWindow(
            since=None if since is None else datetime.fromisoformat(since),
            until=None if until is None else datetime.fromisoformat(until),
        )
        actual = _aggregated(engine, window, filters, share_safe)
        # The fixture went through JSON; floats round-trip exactly.
        assert json.loads(json.dumps(actual)) == expected[name], name
        assert actual == _reference(engine, window, filters, share_safe), name


def test_insights_include_calls_from_a_turn_started_the_previous_day(
    make_engine: Any,
) -> None:
    engine = make_engine("midnight")
    ingest_snapshot(engine, midnight_snapshot())
    window = ExportWindow(
        since=datetime.fromisoformat("2026-08-04T00:00:00+00:00"),
        until=datetime.fromisoformat("2026-08-05T00:00:00+00:00"),
    )
    filters = ReportFilters()
    actual = _aggregated(engine, window, filters, False)
    assert actual == _reference(engine, window, filters, False)
    assert actual["cache"]["input_tokens"] == 240


@pytest.mark.parametrize("seed", RANDOM_SEEDS)
def test_sql_insights_equal_the_dataset_reference(make_engine: Any, seed: int) -> None:
    engine = make_engine(f"random-{seed}")
    seed_random_database(engine, seed)
    for since, until, providers, projects, machines, share_safe in random_queries(seed):
        window = ExportWindow(since=since, until=until)
        filters = ReportFilters(
            providers=providers, projects=projects, machines=machines
        )
        expected = _reference(engine, window, filters, share_safe)
        actual = _aggregated(engine, window, filters, share_safe)
        assert actual == expected, (seed, since, until, filters, share_safe)
        if share_safe:
            continue
        route = RoutingQuery("claude-sonnet-4-5", "claude-haiku-4-5")
        prices = bundled_pricing()
        with engine.connect() as connection:
            calls, priced, current, simulated = reference_routing(
                connection, window, filters, prices, route
            )
            routing = simulate_routing(connection, window, filters, prices, route)
        assert (routing["calls"], routing["priced_calls"]) == (calls, priced)
        assert routing["current_cost"] == (
            float(current.quantize(COST_QUANTUM, ROUND_HALF_EVEN)) if priced else None
        )
        assert routing["simulated_cost"] == (
            float(simulated.quantize(COST_QUANTUM, ROUND_HALF_EVEN)) if priced else None
        )


def test_sql_insights_keep_unavailable_values_out_of_ratios(make_engine: Any) -> None:
    """A provider without a signal is excluded from numerators and denominators."""
    engine = make_engine("unavailable")
    seed_insights_database(engine)
    indicators = _aggregated(engine, ExportWindow(), ReportFilters(), False)
    # The synthetic Cursor snapshot contains an abort but its adapter does not
    # declare that signal, so the record does not contribute to the rate.
    assert indicators["aborts"]["unavailable_providers"] == ["cursor"]
    assert indicators["aborts"]["aborted_turns"] == 1
    assert indicators["cache"]["unavailable_providers"] == ["cursor"]
    assert indicators["compaction"]["unavailable_providers"] == ["cursor"]
    # Codex declares compactions and contributes turns even without an event.
    assert (indicators["compaction"]["events"], indicators["compaction"]["turns"]) == (
        3,
        8,
    )
    alone = _aggregated(
        engine, ExportWindow(), ReportFilters(providers=("codex",)), False
    )
    assert alone["aborts"] == {
        "providers": ["codex"],
        "unavailable_providers": [],
        "closed_turns": 1,
        "aborted_turns": 0,
        "rate": 0,
    }


def test_high_pressure_threshold_matches_the_sql_rewrite() -> None:
    # insights_sql rewrites 5 * input >= 4 * window without overflow for 4/5 only.
    assert HIGH_PRESSURE == (4, 5)


def _peak_bytes(engine: Engine) -> int:
    tracemalloc.start()
    try:
        aggregate_insights(engine, InsightsQuery())
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_sql_insights_memory_does_not_follow_record_count(tmp_path: Path) -> None:
    """Ten times more records in the same conversations keep the peak flat."""
    from insights_random import seed_dense_database

    small = create_database_engine(tmp_path / "small.sqlite")
    large = create_database_engine(tmp_path / "large.sqlite")
    try:
        seed_dense_database(small, conversations=40, records_per_conversation=50)
        seed_dense_database(large, conversations=40, records_per_conversation=500)
        small_peak = _peak_bytes(small)
        large_peak = _peak_bytes(large)
    finally:
        small.dispose()
        large.dispose()
    assert large_peak < small_peak * 1.5 + 256 * 1024, (small_peak, large_peak)


def test_insights_no_longer_read_the_dashboard_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("dataset materialized")

    monkeypatch.setattr(insights_report, "compute_insights", refuse)
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        seed_insights_database(engine)
        report = aggregate_insights(engine, InsightsQuery())
    finally:
        engine.dispose()
    assert report.indicators["cache"]["providers"] == ["claude", "codex"]


def test_sql_insights_charge_model_and_project_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Distinct model and project names count against the index budget."""
    charged: list[str] = []
    original = dashboard_module._IndexBudget.charge_model_candidate

    def record(budget: Any, value: str) -> None:
        charged.append(value)
        original(budget, value)

    monkeypatch.setattr(dashboard_module._IndexBudget, "charge_model_candidate", record)
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        seed_insights_database(engine)
        cache = aggregate_insights(engine, InsightsQuery()).indicators["cache"]
    finally:
        engine.dispose()
    names = {
        row["label"]
        for row in (*cache["by_model"], *cache["by_project"])
        if row["kind"] == "label"
    }
    assert names
    assert names <= set(charged)
