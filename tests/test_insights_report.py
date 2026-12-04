from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from insights_fixtures import (
    INSIGHTS_CROSSCHECK_FIXTURE,
    TOOL_CANARY,
    InsightBuilder,
    render_insights_crosscheck_fixture,
    seed_insights_database,
)
from report_fixtures import CANARY, PATH_CANARY, tokens
from sqlalchemy.engine import Engine
from typer.testing import CliRunner

from cli_consumption import cli
from cli_consumption import dashboard as dashboard_module
from cli_consumption.dashboard import (
    _dashboard_payload,
    build_dashboard_dataset,
    generate_dashboard,
)
from cli_consumption.insights_report import (
    INSIGHTS_NOTICE,
    MAX_INSIGHT_ROWS,
    InsightsQuery,
    RoutingQuery,
    _cache_rows,
    aggregate_insights,
    compute_insights,
    render_insights,
)
from cli_consumption.models import Snapshot
from cli_consumption.reporting import ExportWindow, ReportFilters, estimate_report
from cli_consumption.storage import create_database_engine, ingest_snapshot
from cli_consumption.usage_report import UsageQueryError

runner = CliRunner()
PRIVATE_LABELS = ("alpha", "beta", "laptop", "desktop", "claude-sonnet-4-5", "gpt-5")


@pytest.fixture
def database(tmp_path: Path) -> Path:
    directory = tmp_path / f"{CANARY}-private-directory"
    directory.mkdir()
    path = directory / "usage.sqlite"
    engine = create_database_engine(path)
    try:
        seed_insights_database(engine)
    finally:
        engine.dispose()
    return path


@pytest.fixture
def engine(database: Path) -> Iterator[Engine]:
    engine = create_database_engine(database)
    yield engine
    engine.dispose()


def _assert_private(output: str, *paths: Path) -> None:
    assert CANARY not in output
    assert PATH_CANARY not in output
    assert TOOL_CANARY not in output
    for path in paths:
        assert str(path) not in output


def _invoke(database: Path, *args: str) -> Any:
    return runner.invoke(
        cli.app,
        ["report", "insights", "--database", str(database), *args],
        env={"COLUMNS": "100", "NO_COLOR": "1"},
    )


def test_crosscheck_fixture_matches_current_insights(tmp_path: Path) -> None:
    expected = INSIGHTS_CROSSCHECK_FIXTURE.read_text(encoding="utf-8")
    assert render_insights_crosscheck_fixture(tmp_path) == expected, (
        "Regenerate with: uv run python tests/insights_fixtures.py"
    )
    for case in json.loads(expected)["cases"]:
        serialized = json.dumps(case["dataset"])
        assert CANARY not in serialized
        assert PATH_CANARY not in serialized
        # Tool names stay in the detailed dataset but never reach an indicator.
        assert TOOL_CANARY not in json.dumps(case["expected"])
        if case["name"] == "share-safe":
            assert TOOL_CANARY not in serialized


def test_indicators_match_the_documented_definitions(engine: Engine) -> None:
    indicators = aggregate_insights(engine, InsightsQuery()).to_dict()["indicators"]

    cache = indicators["cache"]
    assert cache["providers"] == ["claude", "codex"]
    assert cache["unavailable_providers"] == ["cursor"]
    assert (cache["cache_read_tokens"], cache["input_tokens"]) == (330_000, 540_000)
    assert cache["rate"] == pytest.approx(330_000 / 540_000, abs=1e-6)
    assert (cache["low_cache_sessions"], cache["eligible_sessions"]) == (1, 3)

    compaction = indicators["compaction"]
    assert compaction["unavailable_providers"] == ["codex", "cursor"]
    assert (compaction["events"], compaction["turns"]) == (3, 7)
    assert compaction["frequent_sessions"] == 1
    assert [week["week"] for week in compaction["trend"]] == [
        "2026-08-03",
        "2026-08-10",
    ]

    assert indicators["pressure"] == {
        "providers": ["codex"],
        "unavailable_providers": ["claude", "cursor"],
        "sampled_sessions": 2,
        "high_pressure_sessions": 1,
        "share": 0.5,
    }
    aborts = indicators["aborts"]
    assert aborts["providers"] == ["claude", "cursor"]
    assert (aborts["aborted_turns"], aborts["closed_turns"]) == (2, 8)
    work = indicators["work_items"]
    assert (work["failed"], work["finished"], work["providers"]) == (1, 3, ["codex"])
    assert indicators["tool_repeats"] == {
        "providers": ["claude"],
        "unavailable_providers": ["codex", "cursor"],
        "available": True,
        "tool_turns": 2,
        "turns_with_runs": 1,
        "runs": 2,
        "share": 0.5,
    }
    delegation = indicators["delegation"]
    assert (delegation["delegated_tokens"], delegation["total_tokens"]) == (
        21_000,
        425_500,
    )
    assert delegation["delegated_sessions"] == 1


def test_unavailable_signals_are_null_not_zero(tmp_path: Path) -> None:
    build = InsightBuilder()
    conversation = build.conversation(
        "cursor",
        "cursor-only",
        project="alpha",
        machine="laptop",
        models=["auto"],
        started_at="2026-08-08T10:00:00+00:00",
        ended_at="2026-08-08T10:30:00+00:00",
    )
    turn = build.turn(
        "cursor", conversation, "turn", started_at="2026-08-08T10:00:00+00:00"
    )
    build.call(
        "cursor",
        conversation,
        turn_id=turn,
        timestamp="2026-08-08T10:01:00+00:00",
        model="auto",
        usage=tokens(uncached=0, visible=0),
    )
    engine = create_database_engine(tmp_path / "cursor.sqlite")
    try:
        for snapshot in build.snapshots.values():
            ingest_snapshot(engine, Snapshot.from_dict(snapshot.to_dict()))
        report = aggregate_insights(engine, InsightsQuery())
    finally:
        engine.dispose()
    indicators = report.to_dict()["indicators"]
    for section, key in (
        ("cache", "rate"),
        ("compaction", "per_100_turns"),
        ("aborts", "rate"),
        ("work_items", "rate"),
        ("delegation", "share"),
    ):
        assert indicators[section][key] is None, section
        assert indicators[section]["unavailable_providers"] == ["cursor"], section
    assert indicators["pressure"]["share"] is None
    text = render_insights(report, width=80)
    assert "n/a for cursor: no cache reads recorded" in text
    assert "0.0%" not in text
    for label in ("Low-cache sessions", "Compactions", "Compacted sessions"):
        assert re.search(rf"^  {label} +n/a$", text, re.MULTILINE), label


def test_signal_evidence_is_shared_across_windows_and_surfaces(tmp_path: Path) -> None:
    """A day without cache reads is a measured 0, not n/a, on every surface."""
    build = InsightBuilder()
    for day, cache_read in (("10", 500), ("11", 0)):
        conversation = build.conversation(
            "claude",
            f"claude-{day}",
            project="alpha",
            machine="laptop",
            models=["claude-sonnet-4-5"],
            started_at=f"2026-08-{day}T10:00:00+00:00",
            ended_at=f"2026-08-{day}T10:30:00+00:00",
        )
        turn = build.turn(
            "claude", conversation, "turn", started_at=f"2026-08-{day}T10:00:00+00:00"
        )
        build.call(
            "claude",
            conversation,
            turn_id=turn,
            timestamp=f"2026-08-{day}T10:01:00+00:00",
            model="claude-sonnet-4-5",
            usage=tokens(uncached=1_000, cache_read=cache_read, visible=10),
        )
    tuesday = ExportWindow(
        since=datetime.fromisoformat("2026-08-11T00:00:00+00:00"),
        until=datetime.fromisoformat("2026-08-12T00:00:00+00:00"),
    )
    engine = create_database_engine(tmp_path / "evidence.sqlite")
    try:
        for snapshot in build.snapshots.values():
            ingest_snapshot(engine, Snapshot.from_dict(snapshot.to_dict()))
        terminal = aggregate_insights(engine, InsightsQuery(window=tuesday))
        bounded = build_dashboard_dataset(engine, window=tuesday)
        loaded = build_dashboard_dataset(engine)
        other = build_dashboard_dataset(
            engine, window=tuesday, filters=ReportFilters(providers=("codex",))
        )
    finally:
        engine.dispose()
    cache = terminal.to_dict()["indicators"]["cache"]
    assert cache["rate"] == 0
    assert cache["providers"] == ["claude"]
    assert cache["unavailable_providers"] == []
    # Exported datasets carry the same whole-store evidence for any window, so the
    # dashboard narrowed to Tuesday agrees with the terminal bounded to Tuesday.
    for dataset in (bounded, loaded):
        assert dataset["meta"]["insightSignals"]["cache"] == ["claude"]
        assert compute_insights(dataset)["cache"]["providers"] == ["claude"]
    assert compute_insights(bounded)["cache"]["rate"] == 0
    # Evidence only names providers already present in the selection.
    assert other["meta"]["insightSignals"] == {
        "cache": [],
        "compaction": [],
        "aborts": [],
        "workItems": [],
        "delegation": [],
        "pressure": [],
        "toolRuns": [],
    }
    # The evidence carries provider names only, all of them already selected.
    for dataset in (bounded, loaded, other):
        selected = {row["provider"] for row in dataset["conversations"]}
        for providers in dataset["meta"]["insightSignals"].values():
            assert set(providers) <= selected
            assert all(isinstance(provider, str) for provider in providers)
    # Older datasets without evidence fall back to the records they contain.
    legacy = copy.deepcopy(bounded)
    del legacy["meta"]["insightSignals"]
    assert compute_insights(legacy)["cache"]["rate"] is None


def test_replicated_calls_are_not_cache_evidence(tmp_path: Path) -> None:
    """Only a deduplicated call can show that a provider records cache reads."""
    build = InsightBuilder()
    for day, cache_read in (("10", 0), ("11", 500)):
        conversation = build.conversation(
            "claude",
            f"copy-{day}",
            project="alpha",
            machine="laptop",
            models=["claude-sonnet-4-5"],
            started_at=f"2026-08-{day}T10:00:00+00:00",
            ended_at=f"2026-08-{day}T10:30:00+00:00",
        )
        build.call(
            "claude",
            conversation,
            turn_id=None,
            timestamp=f"2026-08-{day}T10:01:00+00:00",
            model="claude-sonnet-4-5",
            usage=tokens(uncached=1_000, cache_read=cache_read, visible=10),
        )
        # The later copy of one response is a replica (ADR 0010).
        build.snapshot("claude").model_calls[-1]["dedup_key"] = "d" * 64
    engine = create_database_engine(tmp_path / "replicas.sqlite")
    try:
        for snapshot in build.snapshots.values():
            ingest_snapshot(engine, Snapshot.from_dict(snapshot.to_dict()))
        dataset = build_dashboard_dataset(engine)
        cache = aggregate_insights(engine, InsightsQuery()).to_dict()["indicators"][
            "cache"
        ]
    finally:
        engine.dispose()
    assert dataset["meta"]["insightSignals"]["cache"] == []
    assert cache["rate"] is None
    assert cache["unavailable_providers"] == ["claude"]


def test_signal_evidence_is_scoped_to_outputs_that_render_it(engine: Engine) -> None:
    detailed = build_dashboard_dataset(engine)["meta"]["insightSignals"]
    shared = build_dashboard_dataset(engine, share_safe=True)["meta"]["insightSignals"]
    assert detailed["toolRuns"]
    # Share-safe output disables repeated tool runs, so it reveals no tool evidence.
    assert shared["toolRuns"] == []
    assert {key: value for key, value in shared.items() if key != "toolRuns"} == {
        key: value for key, value in detailed.items() if key != "toolRuns"
    }
    # Conversation list and detail payloads never run the whole-store probes.
    assert "insightSignals" not in _dashboard_payload(engine)["meta"]


def test_empty_database_reports_every_indicator_as_unavailable(tmp_path: Path) -> None:
    engine = create_database_engine(tmp_path / "empty.sqlite")
    try:
        report = aggregate_insights(engine, InsightsQuery())
    finally:
        engine.dispose()
    indicators = report.to_dict()["indicators"]
    assert indicators["cache"]["rate"] is None
    assert indicators["compaction"]["trend"] == []
    assert indicators["tool_repeats"]["share"] is None
    assert "n/a" in render_insights(report, width=80)


def test_report_insights_text_and_json(database: Path) -> None:
    text = _invoke(database)
    payload = _invoke(database, "--json")

    assert text.exit_code == payload.exit_code == 0, text.output + payload.output
    assert "Cache efficiency" in text.stdout
    assert "not a measure of quality, productivity, or billing" in text.stdout
    assert "technical status, not task quality" in text.stdout
    assert "docs/usage.md#usage-insights" in text.stdout
    document = json.loads(payload.stdout)
    assert document["schema"] == "cli-consumption/usage-insights"
    assert document["schema_version"] == 1
    assert document["notice"] == INSIGHTS_NOTICE
    assert document["routing"] is None
    assert set(document["indicators"]) == {
        "aborts",
        "cache",
        "compaction",
        "delegation",
        "pressure",
        "tool_repeats",
        "work_items",
    }
    _assert_private(text.output + payload.output, database)


def test_report_insights_share_safe_pseudonymizes_labels(database: Path) -> None:
    result = _invoke(
        database,
        "--json",
        "--share-safe",
        "--project",
        "beta",
        "--route-from",
        "claude-sonnet-4-5",
        "--route-to",
        "claude-haiku-4-5",
    )
    text = _invoke(database, "--share-safe")

    assert result.exit_code == text.exit_code == 0, result.output + text.output
    document = json.loads(result.stdout)
    assert document["share_safe"] is True
    assert document["filters"]["projects"] == ["project-1"]
    assert document["indicators"]["tool_repeats"]["available"] is False
    assert document["indicators"]["tool_repeats"]["share"] is None
    assert document["routing"]["source_model"].startswith("model-")
    for row in document["indicators"]["cache"]["by_model"]:
        assert row["kind"] == "remainder" or row["label"].startswith("model-")
    output = result.output + text.output
    for label in PRIVATE_LABELS:
        assert label not in output
    assert "n/a in share-safe output" in text.stdout
    _assert_private(output, database)


def test_routing_simulation_scales_and_reports_unpriced_calls(engine: Engine) -> None:
    full = aggregate_insights(
        engine,
        InsightsQuery(routing=RoutingQuery("claude-sonnet-4-5", "claude-haiku-4-5")),
    ).routing
    half = aggregate_insights(
        engine,
        InsightsQuery(
            routing=RoutingQuery(
                "claude-sonnet-4-5", "claude-haiku-4-5", Decimal("0.5")
            )
        ),
    ).routing
    assert full is not None and half is not None
    assert (full["calls"], full["priced_calls"], full["unpriced_calls"]) == (6, 6, 0)
    assert full["estimated_difference"] < 0
    assert half["current_cost"] == full["current_cost"]
    assert half["estimated_difference"] == pytest.approx(
        full["estimated_difference"] / 2, abs=1e-6
    )
    assert half["simulated_cost"] == pytest.approx(
        half["current_cost"] + half["estimated_difference"], abs=1e-6
    )

    unknown = aggregate_insights(
        engine,
        InsightsQuery(routing=RoutingQuery("claude-sonnet-4-5", "unpriced-model-x")),
    ).routing
    assert unknown is not None
    assert (unknown["priced_calls"], unknown["unpriced_calls"]) == (0, 6)
    assert unknown["current_cost"] is None
    assert unknown["estimated_difference"] is None

    # Cursor records no token counters: its calls are never priced as zero.
    unmeasured = aggregate_insights(
        engine, InsightsQuery(routing=RoutingQuery("auto", "claude-haiku-4-5"))
    ).routing
    assert unmeasured is not None
    assert (unmeasured["calls"], unmeasured["priced_calls"]) == (1, 0)
    assert unmeasured["simulated_cost"] is None


def test_routing_reprices_only_calls_inside_the_window(engine: Engine) -> None:
    def routed(since: str, until: str, *, share_safe: bool = False) -> int:
        routing = aggregate_insights(
            engine,
            InsightsQuery(
                window=ExportWindow(
                    since=datetime.fromisoformat(since),
                    until=datetime.fromisoformat(until),
                ),
                share_safe=share_safe,
                routing=RoutingQuery("claude-sonnet-4-5", "claude-haiku-4-5"),
            ),
        ).routing
        assert routing is not None
        return routing["calls"]

    # The parent conversation overlaps this window, but none of its calls do.
    assert routed("2026-08-11T00:00:00+00:00", "2026-08-13T00:00:00+00:00") == 0
    assert routed("2026-08-04T00:00:00+00:00", "2026-08-06T00:00:00+00:00") == 2
    assert (
        routed(
            "2026-08-04T12:00:00+00:00", "2026-08-06T00:00:00+00:00", share_safe=True
        )
        == 2
    )


def test_cache_rows_mark_only_the_aggregate_as_remainder() -> None:
    calls: list[dict[str, Any]] = [
        {
            "model": f"model-{index:02d}",
            "input_tokens": 1_000 + index,
            "cached_input_tokens": 1,
        }
        for index in range(MAX_INSIGHT_ROWS + 1)
    ]
    exact = _cache_rows(calls[:MAX_INSIGHT_ROWS], lambda call: call["model"], "Other")
    assert [row["kind"] for row in exact] == ["label"] * MAX_INSIGHT_ROWS
    bounded = _cache_rows(calls, lambda call: call["model"], "Other")
    assert [row["kind"] for row in bounded][-2:] == ["label", "remainder"]
    assert sum(row["input_tokens"] for row in bounded) == 11 * 1_000 + 55


@pytest.mark.parametrize(
    ("source", "target", "share", "code"),
    [
        ("", "claude-haiku-4-5", Decimal(1), "invalid_route_model"),
        ("claude-sonnet-4-5", f"{CANARY} \x1b[31m", Decimal(1), "invalid_route_model"),
        ("claude-sonnet-4-5", "claude-haiku-4-5", Decimal(0), "invalid_route_share"),
        (
            "claude-sonnet-4-5",
            "claude-haiku-4-5",
            Decimal("1.01"),
            "invalid_route_share",
        ),
    ],
)
def test_routing_query_rejects_invalid_input(
    source: str, target: str, share: Decimal, code: str
) -> None:
    with pytest.raises(UsageQueryError) as error:
        RoutingQuery(source, target, share)
    assert error.value.code == code


@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        (["--by", "model"], "unsupported_insights_options"),
        (["--model", "gpt-5"], "unsupported_insights_options"),
        (["--route-from", "gpt-5"], "unsupported_insights_options"),
        (["--route-to", "gpt-5"], "unsupported_insights_options"),
        (
            ["--route-from", "gpt-5", "--route-to", "gpt-5-mini", "--route-share", "0"],
            "invalid_route_share",
        ),
        (
            [
                "--route-from",
                "gpt-5",
                "--route-to",
                "gpt-5-mini",
                "--route-share",
                "101",
            ],
            "invalid_route_share",
        ),
        (
            ["--route-from", f"{CANARY}/../x y", "--route-to", "gpt-5"],
            "invalid_route_model",
        ),
        (
            [
                "--route-from",
                "gpt-5",
                "--route-to",
                "gpt-5-mini",
                "--route-share",
                CANARY,
            ],
            "invalid_route_share",
        ),
        (["--route-share", "50"], "unsupported_insights_options"),
        (["--provider", CANARY], "unknown_provider"),
        (["--since", CANARY], "invalid_window"),
    ],
)
def test_report_insights_rejects_options_with_fixed_codes(
    database: Path, arguments: list[str], code: str
) -> None:
    payload = _invoke(database, "--json", *arguments)
    text = _invoke(database, *arguments)

    assert payload.exit_code == text.exit_code == 2
    assert json.loads(payload.stdout) == {"error": {"code": code}}
    assert text.stdout == ""
    assert text.stderr
    _assert_private(payload.output + text.output, database)


@pytest.mark.parametrize("view", ["daily", "session", "blocks"])
def test_route_options_are_rejected_outside_insights(database: Path, view: str) -> None:
    result = runner.invoke(
        cli.app,
        [
            "report",
            view,
            "--database",
            str(database),
            "--json",
            "--route-from",
            "gpt-5",
            "--route-to",
            "gpt-5-mini",
        ],
    )
    assert result.exit_code == 2
    assert json.loads(result.stdout) == {"error": {"code": "unsupported_route_options"}}


def test_hostile_labels_are_sanitized_in_the_terminal(engine: Engine) -> None:
    # Ingestion already rejects control characters; the renderer must not rely on it.
    report = aggregate_insights(engine, InsightsQuery())
    hostile = "proj\x1b]8;;https://evil.invalid\x07link\x1b[2J\u202e"
    indicators = copy.deepcopy(report.indicators)
    indicators["cache"]["by_project"][0]["label"] = hostile
    indicators["aborts"]["unavailable_providers"] = [hostile]
    text = render_insights(replace(report, indicators=indicators), width=80)
    assert "\x1b" not in text
    assert "\x07" not in text
    assert "\u202e" not in text


def test_filtered_dataset_keeps_unfiltered_providers_out(engine: Engine) -> None:
    dataset = build_dashboard_dataset(
        engine, filters=ReportFilters(providers=("codex",))
    )
    indicators = compute_insights(dataset)
    assert indicators["cache"]["providers"] == ["codex"]
    assert indicators["aborts"]["providers"] == []
    assert indicators["aborts"]["unavailable_providers"] == ["codex"]
    assert indicators["aborts"]["rate"] is None


def test_dashboard_html_carries_the_insights_widget_offline(
    engine: Engine, tmp_path: Path
) -> None:
    output = tmp_path / "dashboard.html"
    generate_dashboard(engine, output)
    html = output.read_text(encoding="utf-8")
    assert '"type":"usage-insights"' in html
    assert "not a measure of quality, productivity, or billing" in html
    assert "connect-src 'none'" in html
    for prohibited in ("https://", "<script src", "fetch(", "XMLHttpRequest"):
        assert prohibited not in html
    assert CANARY not in html
    assert PATH_CANARY not in html


LIMIT_HINT = "narrow the report with --since and/or --until"


def _selected_records(database: Path) -> int:
    engine = create_database_engine(database)
    try:
        with engine.connect() as connection:
            return estimate_report(connection, ExportWindow()).records
    finally:
        engine.dispose()


@pytest.mark.parametrize("share_safe", [False, True])
def test_report_insights_limit_names_the_record_limit(
    database: Path, monkeypatch: pytest.MonkeyPatch, share_safe: bool
) -> None:
    records = _selected_records(database)
    mode = ["--share-safe"] if share_safe else []
    monkeypatch.setattr(dashboard_module, "MAX_DASHBOARD_RECORDS", records - 1)

    payload = _invoke(database, "--json", *mode)
    text = _invoke(database, *mode)

    assert payload.exit_code == text.exit_code == 2
    assert json.loads(payload.stdout) == {
        "error": {
            "code": "report_limit_exceeded",
            "hint": LIMIT_HINT,
            "limit": "records",
        }
    }
    assert payload.stderr == text.stdout == ""
    subject = "share-safe report selection" if share_safe else "report selection"
    assert text.stderr == (
        f"The {subject} exceeds the 250,000-record selection limit; {LIMIT_HINT}.\n"
    )
    assert ("share-safe" in text.stderr) is share_safe
    output = payload.output + text.output
    for label in PRIVATE_LABELS:
        assert label not in output
    _assert_private(output, database)


def test_report_insights_and_dashboard_share_the_record_threshold(
    database: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    records = _selected_records(database)
    export = ["export", "--database", str(database), "--json"]

    monkeypatch.setattr(dashboard_module, "MAX_DASHBOARD_RECORDS", records)
    insights_at = _invoke(database, "--json")
    dashboard_at = runner.invoke(cli.app, [*export, "--output", str(tmp_path / "at")])
    assert insights_at.exit_code == dashboard_at.exit_code == 0, (
        insights_at.output + dashboard_at.output
    )
    assert json.loads(insights_at.stdout)["schema"] == "cli-consumption/usage-insights"

    monkeypatch.setattr(dashboard_module, "MAX_DASHBOARD_RECORDS", records - 1)
    insights_over = _invoke(database, "--json")
    dashboard_over = runner.invoke(
        cli.app, [*export, "--output", str(tmp_path / "over")]
    )
    assert insights_over.exit_code == dashboard_over.exit_code == 2
    assert json.loads(insights_over.stdout)["error"]["code"] == "report_limit_exceeded"
    assert json.loads(dashboard_over.stdout)["error"]["code"] == (
        "dashboard_limit_exceeded"
    )


@pytest.mark.parametrize(
    ("limit", "attribute", "description"),
    [
        (
            "selected_bytes",
            "MAX_DASHBOARD_ESTIMATED_BYTES",
            "the 128 MiB selected-value limit",
        ),
        (
            "index_bytes",
            "MAX_DASHBOARD_INDEX_BYTES",
            "the 128 MiB identifier and label index limit",
        ),
    ],
)
def test_report_insights_limit_names_the_size_limits(
    database: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    attribute: str,
    description: str,
) -> None:
    monkeypatch.setattr(dashboard_module, attribute, 1)

    payload = _invoke(database, "--json")
    text = _invoke(database)

    assert payload.exit_code == text.exit_code == 2
    assert json.loads(payload.stdout)["error"] == {
        "code": "report_limit_exceeded",
        "hint": LIMIT_HINT,
        "limit": limit,
    }
    assert text.stderr == (
        f"The report selection exceeds {description}; {LIMIT_HINT}.\n"
    )
    _assert_private(payload.output + text.output, database)


def test_report_limit_without_a_known_reason_stays_generic(
    database: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = f"{CANARY}-reason"

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise dashboard_module.DashboardLimitError(secret)

    monkeypatch.setattr(dashboard_module, "_enforce_estimate", refuse)

    payload = _invoke(database, "--json")
    text = _invoke(database)

    assert json.loads(payload.stdout)["error"]["limit"] == "other"
    assert text.stderr == (
        f"The report selection exceeds a safe report limit; {LIMIT_HINT}.\n"
    )
    _assert_private(payload.output + text.output, database)
