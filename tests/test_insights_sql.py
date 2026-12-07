"""SQL insights preserve report behavior on both database dialects."""

from __future__ import annotations

import json
import tracemalloc
from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from insights_fixtures import (
    INSIGHTS_CROSSCHECK_CASES,
    INSIGHTS_CROSSCHECK_FIXTURE,
    seed_insights_database,
)
from insights_random import seed_dense_database
from report_fixtures import midnight_snapshot
from sqlalchemy import update
from sqlalchemy.engine import Engine
from storage_helpers import postgresql_engine

from cli_consumption import dashboard as dashboard_module
from cli_consumption.insights_report import (
    InsightsQuery,
    RoutingQuery,
    aggregate_insights,
)
from cli_consumption.reporting import ExportWindow, ReportFilters
from cli_consumption.storage import (
    ContextSample,
    ModelCall,
    create_database_engine,
    ingest_snapshot,
)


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


def test_postgresql_insights_match_the_crosscheck_fixture() -> None:
    """PostgreSQL reproduces the same cases as SQLite and TypeScript."""
    expected = {
        case["name"]: case["expected"]
        for case in json.loads(INSIGHTS_CROSSCHECK_FIXTURE.read_text("utf-8"))["cases"]
    }
    with postgresql_engine() as engine:
        seed_insights_database(engine)
        for name, since, until, filters, share_safe in INSIGHTS_CROSSCHECK_CASES:
            window = ExportWindow(
                since=None if since is None else datetime.fromisoformat(since),
                until=None if until is None else datetime.fromisoformat(until),
            )
            actual = _aggregated(engine, window, filters, share_safe)
            assert actual == expected[name], name


def test_insights_include_calls_from_a_turn_started_the_previous_day(
    make_engine: Any,
) -> None:
    engine = make_engine("midnight")
    ingest_snapshot(engine, midnight_snapshot())
    window = ExportWindow(
        since=datetime.fromisoformat("2026-08-04T00:00:00+00:00"),
        until=datetime.fromisoformat("2026-08-05T00:00:00+00:00"),
    )
    report = aggregate_insights(
        engine,
        InsightsQuery(
            window=window,
            routing=RoutingQuery(
                "claude-sonnet-4-5", "claude-opus-4-5", Decimal("0.37")
            ),
        ),
    )
    assert report.indicators["cache"]["input_tokens"] == 240
    assert report.routing is not None
    assert (report.routing["calls"], report.routing["priced_calls"]) == (2, 2)
    assert report.routing["current_cost"] == 0.00072
    assert report.routing["simulated_cost"] == 0.000898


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


def test_sql_insights_handle_bigint_counters(make_engine: Any) -> None:
    engine = make_engine("bigint")
    seed_insights_database(engine)
    large = 2**62
    # Keep one sample on the 4/5 boundary and one just below it, where multiplying
    # by 5 would overflow. The six Sonnet calls also sum to more than a BIGINT.
    window = 5 * ((2**63 - 1) // 5)
    boundary = window * 4 // 5
    with engine.begin() as connection:
        connection.execute(
            update(ContextSample)
            .where(ContextSample.input_tokens == 80_000)
            .values(input_tokens=boundary, context_window_tokens=window)
        )
        connection.execute(
            update(ContextSample)
            .where(ContextSample.input_tokens == 79_999)
            .values(input_tokens=boundary - 1, context_window_tokens=window)
        )
        connection.execute(
            update(ModelCall)
            .where(ModelCall.model == "claude-sonnet-4-5")
            .values(input_tokens=large, cached_input_tokens=large // 2)
        )

    indicators = _aggregated(engine, ExportWindow(), ReportFilters(), False)
    assert indicators["pressure"]["sampled_sessions"] == 2
    assert indicators["pressure"]["high_pressure_sessions"] == 1
    assert indicators["cache"]["input_tokens"] == 6 * large + 140_000
    assert indicators["cache"]["cache_read_tokens"] == 3 * large + 100_000


def _peak_bytes(engine: Engine) -> int:
    tracemalloc.start()
    try:
        aggregate_insights(engine, InsightsQuery())
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_sql_insights_memory_does_not_follow_record_count(tmp_path: Path) -> None:
    """Ten times more records in the same conversations keep the peak flat."""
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
