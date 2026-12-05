"""Estimated cost in the dashboard dataset, the offline HTML, and CSV exports."""

from __future__ import annotations

import csv
import json
import os
from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from report_fixtures import CANARY, PATH_CANARY
from sqlalchemy.engine import Engine
from test_report_cost import PRICED_MODEL, UNKNOWN_MODEL, _snapshots
from typer.testing import CliRunner

from cli_consumption.api import create_app
from cli_consumption.cli import app
from cli_consumption.dashboard import build_dashboard_dataset, generate_dashboard
from cli_consumption.exporting import MODEL_CALL_COST_COLUMNS, export_csv
from cli_consumption.pricing import bundled_pricing, load_pricing
from cli_consumption.reporting import ExportWindow, ReportFilters
from cli_consumption.storage import create_database_engine, ingest_snapshot
from cli_consumption.usage_report import UsageQuery, aggregate_usage

runner = CliRunner()
DATASET_PREFIX = "globalThis.__CLI_CONSUMPTION_DATASET__="


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_database_engine(tmp_path / "cost.sqlite")
    for snapshot in _snapshots():
        ingest_snapshot(engine, snapshot)
    yield engine
    engine.dispose()


def _override(
    tmp_path: Path, rate: float = 1000, *, model: str = UNKNOWN_MODEL
) -> Path:
    path = tmp_path / "prices.json"
    path.write_text(
        json.dumps(
            {
                "schema": "cli-consumption/pricing-override",
                "schema_version": 1,
                "version": "team-1",
                "currency": "USD",
                "models": {model: {"rates": {"input": rate, "output": rate}}},
            }
        ),
        encoding="utf-8",
    )
    return path


def _embedded_dataset(html: str) -> dict[str, Any]:
    start = html.index(DATASET_PREFIX) + len(DATASET_PREFIX)
    dataset, _ = json.JSONDecoder().raw_decode(html, start)
    return dataset


def _costs(dataset: dict[str, Any]) -> list[float | None]:
    return [call["estimatedCost"] for call in dataset["modelCalls"]]


def test_dataset_prices_each_call_and_never_turns_unavailable_into_zero(
    engine: Engine,
) -> None:
    dataset = build_dashboard_dataset(engine)
    prices = bundled_pricing()

    assert dataset["meta"]["pricing"] == {
        "currency": "USD",
        "version": prices.version,
        "effectiveDate": prices.effective_date.isoformat(),
        "overrideVersion": None,
    }
    costs = {call["model"]: call["estimatedCost"] for call in dataset["modelCalls"]}
    assert costs[PRICED_MODEL] == pytest.approx(0.041)
    assert costs["gpt-6.2-sol"] == pytest.approx(0.079)
    # Unknown models and non-additive providers stay unavailable, never zero.
    assert costs[UNKNOWN_MODEL] is None
    assert costs["gpt-5"] is None
    report = aggregate_usage(engine, UsageQuery()).to_dict()
    priced = [cost for cost in _costs(dataset) if cost is not None]
    assert sum(priced) == pytest.approx(report["totals"]["estimated_cost"])

    conversations = {
        row["provider"]: (
            row["estimatedCost"],
            row["pricedCalls"],
            row["unpricedCalls"],
        )
        for row in dataset["conversations"]
    }
    assert conversations["claude"] == (pytest.approx(0.041), 1, 1)
    assert conversations["codex"] == (pytest.approx(0.079), 1, 0)
    assert conversations["copilot"] == (None, 0, 1)


def test_dataset_cost_uses_override_and_reports_its_version(
    engine: Engine, tmp_path: Path
) -> None:
    dataset = build_dashboard_dataset(engine, pricing=load_pricing(_override(tmp_path)))

    assert dataset["meta"]["pricing"]["overrideVersion"] == "team-1"
    costs = {call["model"]: call["estimatedCost"] for call in dataset["modelCalls"]}
    assert costs[UNKNOWN_MODEL] == pytest.approx(1.01)
    assert costs["gpt-5"] is None
    assert str(tmp_path) not in json.dumps(dataset)


def test_share_safe_dataset_keeps_estimates_without_private_labels(
    engine: Engine,
) -> None:
    detailed = build_dashboard_dataset(engine)
    dataset = build_dashboard_dataset(engine, share_safe=True)
    text = json.dumps(dataset)

    assert CANARY not in text
    assert PRICED_MODEL not in text
    assert UNKNOWN_MODEL not in text
    # Aliasing happens after pricing, so estimates match the detailed dataset.
    assert sorted(_costs(dataset), key=str) == sorted(_costs(detailed), key=str)
    assert set(dataset["meta"]["pricing"]) == {
        "currency",
        "version",
        "effectiveDate",
        "overrideVersion",
    }
    assert "routingPrices" not in dataset["meta"]
    cost_fields = {"estimatedCost", "pricedCalls", "unpricedCalls"}
    for conversation in dataset["conversations"]:
        assert cost_fields <= set(conversation)
    for call in dataset["modelCalls"]:
        assert "routingCacheWrite1h" not in call
        assert "cache_write_1h_input_tokens" not in call


def test_routing_rates_preserve_override_precision(
    engine: Engine, tmp_path: Path
) -> None:
    rate = "0.055555555555555555555555555564"
    model = "gpt-6.2-sol"
    override = _override(tmp_path, model=model)
    override.write_text(
        override.read_text(encoding="utf-8").replace("1000", rate),
        encoding="utf-8",
    )
    dataset = build_dashboard_dataset(engine, pricing=load_pricing(override))
    assert dataset["meta"]["routingPrices"][model]["rates"]["input"] == rate


@pytest.mark.parametrize(
    ("since", "until", "includes_split"),
    [
        ("09:01", "09:03", True),
        ("09:00", "09:01", False),
    ],
    ids=["at-since", "at-until"],
)
def test_routing_one_hour_cache_split_respects_export_bounds(
    engine: Engine, tmp_path: Path, since: str, until: str, includes_split: bool
) -> None:
    dataset = build_dashboard_dataset(
        engine,
        pricing=load_pricing(_override(tmp_path)),
        window=ExportWindow(
            since=datetime.fromisoformat(f"2026-11-02T{since}:00+00:00"),
            until=datetime.fromisoformat(f"2026-11-02T{until}:00+00:00"),
        ),
    )
    call = next(row for row in dataset["modelCalls"] if row["model"] == PRICED_MODEL)
    assert call["timestamp"] == "2026-11-02T09:01:00.000000+00:00"
    assert call["estimatedCost"] == pytest.approx(0.041)
    if includes_split:
        assert call["routingCacheWrite1h"] == 1_000
    else:
        assert "routingCacheWrite1h" not in call


@pytest.mark.parametrize("share_safe", [False, True])
def test_offline_routing_omits_overrides_without_calls_in_the_window(
    engine: Engine, tmp_path: Path, share_safe: bool
) -> None:
    override = _override(tmp_path)
    document = json.loads(override.read_text(encoding="utf-8"))
    private_rate = 9876.5432101234
    models = document["models"]
    models["gpt-5.4-mini"] = {"rates": {"input": private_rate, "output": 1}}
    models["claude-opus-4-5"] = {
        "aliases": [PRICED_MODEL],
        "rates": {
            "input": 5,
            "output": 25,
            "cache_read": 0.5,
            "cache_write": 6.25,
            "cache_write_1h": private_rate,
        },
    }
    override.write_text(json.dumps(document), encoding="utf-8")
    output = tmp_path / "dashboard.html"
    generate_dashboard(
        engine,
        output,
        share_safe=share_safe,
        pricing=load_pricing(override),
        window=ExportWindow(
            since=datetime.fromisoformat("2026-11-02T09:01:30+00:00"),
            until=datetime.fromisoformat("2026-11-02T09:03:00+00:00"),
        ),
    )
    html = output.read_text(encoding="utf-8")
    assert str(private_rate) not in html
    embedded = _embedded_dataset(html)
    if share_safe:
        assert "routingPrices" not in embedded["meta"]
    else:
        # The older call is still in the overlapping conversation's row dataset.
        older_call = next(
            call for call in embedded["modelCalls"] if call["model"] == PRICED_MODEL
        )
        assert older_call["estimatedCost"] == pytest.approx(
            (31_000 + 1_000 * private_rate) / 1_000_000
        )
        assert "routingCacheWrite1h" not in older_call
        rates = embedded["meta"]["routingPrices"]
        assert PRICED_MODEL not in rates
        assert rates[UNKNOWN_MODEL]["rates"]["input"] == "1000"
        for label in ("gpt-5.4-mini", "claude-opus-4-5"):
            bundled_rate = bundled_pricing().models[label].rates.input
            assert rates[label]["rates"]["input"] == str(bundled_rate)


@pytest.mark.parametrize("share_safe", [False, True])
def test_offline_html_embeds_the_same_estimates(
    engine: Engine, tmp_path: Path, share_safe: bool
) -> None:
    output = tmp_path / "dashboard.html"
    generate_dashboard(engine, output, share_safe=share_safe)
    html = output.read_text(encoding="utf-8")
    embedded = _embedded_dataset(html)
    built = build_dashboard_dataset(engine, share_safe=share_safe)

    assert embedded["meta"]["pricing"] == built["meta"]["pricing"]
    assert _costs(embedded) == _costs(built)
    assert [row["estimatedCost"] for row in embedded["conversations"]] == [
        row["estimatedCost"] for row in built["conversations"]
    ]
    assert PATH_CANARY not in html
    assert "cache_write_1h_input_tokens" not in html
    if share_safe:
        assert CANARY not in html
        assert PRICED_MODEL not in html
        assert "routingPrices" not in embedded["meta"]
        assert not any("routingCacheWrite1h" in call for call in embedded["modelCalls"])
    else:
        rates = embedded["meta"]["routingPrices"]
        assert rates == built["meta"]["routingPrices"]
        assert set(rates) == {*bundled_pricing().models, PRICED_MODEL}
        assert set(rates[PRICED_MODEL]) == {"rates", "longContext"}
        assert rates[PRICED_MODEL]["rates"]["cache_write_1h"] is not None
        assert [
            call["routingCacheWrite1h"]
            for call in embedded["modelCalls"]
            if "routingCacheWrite1h" in call
        ] == [1_000]


def test_csv_model_calls_carry_estimates_and_leave_unavailable_empty(
    engine: Engine, tmp_path: Path
) -> None:
    export_csv(engine, tmp_path / "csv")
    with (tmp_path / "csv" / "model_calls.csv").open(
        newline="", encoding="utf-8"
    ) as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        rows = {row["model"]: row for row in reader}

    assert fieldnames[-len(MODEL_CALL_COST_COLUMNS) :] == list(MODEL_CALL_COST_COLUMNS)
    assert "cache_write_1h_input_tokens" not in fieldnames
    assert not any(fieldname.startswith("routing") for fieldname in fieldnames)
    assert Decimal(rows[PRICED_MODEL]["estimated_cost"]) == Decimal("0.041")
    assert Decimal(rows["gpt-6.2-sol"]["estimated_cost"]) == Decimal("0.079")
    assert rows[UNKNOWN_MODEL]["estimated_cost"] == ""
    assert rows["gpt-5"]["estimated_cost"] == ""
    for row in rows.values():
        assert row["pricing_currency"] == "USD"
        assert row["pricing_version"] == bundled_pricing().version
        assert row["pricing_override_version"] == ""
    # Other tables keep their stored columns only.
    with (tmp_path / "csv" / "conversations.csv").open(
        newline="", encoding="utf-8"
    ) as handle:
        assert "estimated_cost" not in (csv.DictReader(handle).fieldnames or [])


def test_export_command_applies_pricing_override(
    engine: Engine, tmp_path: Path
) -> None:
    output = tmp_path / "out"
    result = runner.invoke(
        app,
        [
            "export",
            "--database",
            str(tmp_path / "cost.sqlite"),
            "--output",
            str(output),
            "--csv",
            "--pricing",
            str(_override(tmp_path)),
        ],
    )

    assert result.exit_code == 0, result.output
    with (output / "model_calls.csv").open(newline="", encoding="utf-8") as handle:
        rows = {row["model"]: row for row in csv.DictReader(handle)}
    assert Decimal(rows[UNKNOWN_MODEL]["estimated_cost"]) == Decimal("1.01")
    assert rows[UNKNOWN_MODEL]["pricing_override_version"] == "team-1"
    dataset = _embedded_dataset((output / "dashboard.html").read_text(encoding="utf-8"))
    assert dataset["meta"]["pricing"]["overrideVersion"] == "team-1"
    assert str(tmp_path) not in (output / "dashboard.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("json_output", [True, False])
def test_export_command_rejects_bad_overrides_without_echo(
    engine: Engine, tmp_path: Path, json_output: bool
) -> None:
    path = tmp_path / f"{CANARY}-prices.json"
    path.write_text(f'{{"secret": "{CANARY}"}}', encoding="utf-8")
    output = tmp_path / "out"
    arguments = [
        "export",
        "--database",
        str(tmp_path / "cost.sqlite"),
        "--output",
        str(output),
        "--pricing",
        str(path),
    ]
    if json_output:
        arguments.append("--json")

    result = runner.invoke(app, arguments)

    assert result.exit_code == 2
    assert CANARY not in result.output
    assert PATH_CANARY not in result.output
    assert not (output / "dashboard.html").exists()
    if json_output:
        assert json.loads(result.stdout) == {"error": {"code": "pricing_file_invalid"}}


def _api_query(profile: str) -> dict[str, object]:
    return {
        "version": 1,
        "window": {"since": "2026-11-01T00:00:00Z", "until": "2026-12-01T00:00:00Z"},
        "filters": {"providers": [], "machines": [], "projects": [], "models": []},
        "profile": profile,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("profile", ["detailed", "share-safe"])
async def test_reporting_api_serves_estimates_in_every_response(
    engine: Engine, profile: str
) -> None:
    read_value = "-".join(("read", "cost"))
    headers = {"Authorization": f"Bearer {read_value}"}
    transport = httpx.ASGITransport(app=create_app(engine, read_token=read_value))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://collector.test"
    ) as client:
        dashboard = await client.post(
            "/api/v1/reporting/dashboard", json=_api_query(profile), headers=headers
        )
        page = await client.post(
            "/api/v1/reporting/conversations",
            json={
                "query": _api_query(profile),
                "sort": "provider",
                "direction": "asc",
                "pageSize": 10,
                "cursor": None,
            },
            headers=headers,
        )
        reference = page.json()["items"][0]["conversationRef"]
        detail = await client.post(
            "/api/v1/reporting/conversation",
            json={"query": _api_query(profile), "conversationRef": reference},
            headers=headers,
        )

    assert dashboard.status_code == page.status_code == detail.status_code == 200
    assert dashboard.json()["meta"]["pricing"]["version"] == bundled_pricing().version
    assert sorted(_costs(dashboard.json()), key=str) == sorted(
        [pytest.approx(0.041), pytest.approx(0.079), None, None], key=str
    )
    pricing = dashboard.json()["meta"]["pricing"]
    assert page.json()["pricing"] == pricing
    assert detail.json()["pricing"] == pricing
    for payload in (page.json(), detail.json()):
        assert "routingPrices" not in json.dumps(payload)
        assert "routingCacheWrite1h" not in json.dumps(payload)
    if profile == "share-safe":
        assert "routingPrices" not in dashboard.text
        assert "routingCacheWrite1h" not in dashboard.text
    else:
        assert PRICED_MODEL in dashboard.json()["meta"]["routingPrices"]
        assert "routingCacheWrite1h" in dashboard.text
    items = {item["provider"]: item for item in page.json()["items"]}
    assert items["claude"]["estimatedCost"] == pytest.approx(0.041)
    assert (items["claude"]["pricedCalls"], items["claude"]["unpricedCalls"]) == (1, 1)
    assert items["copilot"]["estimatedCost"] is None
    assert detail.json()["conversation"]["estimatedCost"] == pytest.approx(0.041)
    assert sorted(
        (call["estimatedCost"] for call in detail.json()["modelCalls"]), key=str
    ) == [pytest.approx(0.041), None]
    for response in (dashboard, page, detail):
        if profile == "share-safe":
            assert CANARY not in response.text
            assert PRICED_MODEL not in response.text
            assert UNKNOWN_MODEL not in response.text


def test_csv_estimate_stays_exact_and_bounded_for_tiny_override_rates(
    engine: Engine, tmp_path: Path
) -> None:
    export_csv(
        engine,
        tmp_path / "csv",
        pricing=load_pricing(_override(tmp_path, rate=1e-300)),
    )
    with (tmp_path / "csv" / "model_calls.csv").open(
        newline="", encoding="utf-8"
    ) as handle:
        rows = {row["model"]: row for row in csv.DictReader(handle)}

    cell = rows[UNKNOWN_MODEL]["estimated_cost"]
    assert len(cell) < 40
    assert Decimal(cell) > 0
    assert Decimal(rows[PRICED_MODEL]["estimated_cost"]) == Decimal("0.041")


@pytest.mark.parametrize("share_safe", [False, True])
def test_dataset_records_the_selected_model_with_its_share_safe_alias(
    engine: Engine, share_safe: bool
) -> None:
    unfiltered = build_dashboard_dataset(engine, share_safe=share_safe)
    dataset = build_dashboard_dataset(
        engine,
        share_safe=share_safe,
        filters=ReportFilters(models=(PRICED_MODEL,)),
    )

    assert "selectedModels" not in unfiltered["meta"]
    [selected] = dataset["meta"]["selectedModels"]
    if share_safe:
        assert selected.startswith("model-")
        assert PRICED_MODEL not in json.dumps(dataset["meta"])
    else:
        assert selected == PRICED_MODEL
    # The selection keeps whole conversations; the model is applied when shown.
    assert {call["model"] for call in dataset["modelCalls"]} >= {selected}
    assert len({call["model"] for call in dataset["modelCalls"]}) == 2


@pytest.mark.skipif(
    os.environ.get("CLI_CONSUMPTION_BROWSER_GATE") != "1",
    reason="the dedicated CI job installs Chromium and enables the browser gate",
)
@pytest.mark.parametrize("share_safe", [False, True])
def test_model_filtered_export_opens_on_that_model_and_its_cost(
    engine: Engine, tmp_path: Path, share_safe: bool
) -> None:
    from playwright.sync_api import sync_playwright

    output = tmp_path / "dashboard.html"
    generate_dashboard(
        engine,
        output,
        share_safe=share_safe,
        filters=ReportFilters(models=(PRICED_MODEL,)),
    )
    selected = _embedded_dataset(output.read_text(encoding="utf-8"))["meta"][
        "selectedModels"
    ][0]

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(output.resolve().as_uri(), wait_until="load")
        model = page.locator("select#model").input_value()
        headline = (
            page.locator(".metric-card").filter(has_text="Est. cost").first.inner_text()
        )
        browser.close()

    assert model == selected
    # Only the priced model's call counts; without the filter the sum is partial.
    assert "$0.04" in headline
    assert "(partial)" not in headline
