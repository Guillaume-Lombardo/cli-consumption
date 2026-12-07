from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import pytest
from playwright.sync_api import Request, Route, WebSocket, sync_playwright
from report_fixtures import CANARY, PATH_CANARY, seed_crosscheck_database
from test_report_cost import PRICED_MODEL, _snapshots

from cli_consumption.adapters.codex import CodexAdapter
from cli_consumption.dashboard import generate_dashboard
from cli_consumption.dashboard_layouts import DashboardLayoutV1
from cli_consumption.insights_report import (
    InsightsQuery,
    RoutingQuery,
    aggregate_insights,
)
from cli_consumption.models import Snapshot, empty_tokens
from cli_consumption.pricing import load_pricing
from cli_consumption.reporting import ExportWindow
from cli_consumption.storage import (
    create_database_engine,
    ingest_snapshot,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("CLI_CONSUMPTION_BROWSER_GATE") != "1",
    reason=(
        "the dedicated CI job installs Chromium and enables the offline browser gate"
    ),
)

LAYOUT_FIXTURE = Path(__file__).parent / "fixtures" / "dashboard_layout_v1_custom.json"


def test_offline_cache_rate_shows_missing_partial_and_measured_zero(
    tmp_path: Path,
) -> None:
    output = tmp_path / "cache.html"
    engine = create_database_engine(tmp_path / "cache.sqlite")
    try:
        seed_crosscheck_database(engine, "cache-coverage")
        generate_dashboard(engine, output, share_safe=True)
    finally:
        engine.dispose()
    html = output.read_text(encoding="utf-8")
    assert CANARY not in html
    assert PATH_CANARY not in html

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(offline=True)
        page.goto(output.as_uri())
        rate = page.locator("article").filter(
            has=page.get_by_text("Cache read rate", exact=True)
        )
        assert rate.get_by_text("12.5% · partial", exact=True).is_visible()
        assert "50.0% of reported input tokens" in (rate.get_attribute("title") or "")
        for dimension in ("model", "project"):
            table = page.get_by_role("table", name=f"Cache read rate by {dimension}")
            assert table.get_by_text("12.5% · partial, 50.0% covered").is_visible()
        page.locator("#provider").select_option("aider")
        assert rate.get_by_text("n/a · 0.0% covered", exact=True).is_visible()
        page.locator("#provider").select_option("claude")
        assert rate.get_by_text("0.0%", exact=True).is_visible()
        browser.close()


@pytest.mark.parametrize("share_safe", [False, True])
def test_offline_routing_simulation(tmp_path: Path, share_safe: bool) -> None:
    output = tmp_path / "routing.html"
    engine = create_database_engine(tmp_path / "routing.sqlite")
    try:
        seed_crosscheck_database(engine, "priced")
        generate_dashboard(engine, output, share_safe=share_safe)
    finally:
        engine.dispose()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(
            offline=True, viewport={"width": 320, "height": 800}
        )
        page = context.new_page()
        requests: list[str] = []
        page.on("request", lambda request: requests.append(request.url))
        page.goto(output.as_uri())
        page.get_by_text("Routing simulation", exact=True).click()
        if share_safe:
            assert page.get_by_text(
                "Available in detailed reports.", exact=False
            ).is_visible()
            assert page.get_by_label("Source model").count() == 0
        else:
            page.get_by_label("Source model").select_option("claude-opus-4-5")
            page.get_by_label("Target model").select_option(
                "anthropic/claude-haiku-4-5"
            )
            assert page.get_by_text("1 priced · 2 unpriced").is_visible()
            assert page.get_by_text("Estimated change", exact=True).is_visible()
            assert page.get_by_text(
                "Neither an invoice nor a recommendation.", exact=False
            ).is_visible()
            page.get_by_label("Target model").select_option("gpt-5")
            assert page.get_by_text("0 priced · 3 unpriced").is_visible()
            assert page.get_by_label("Share of calls (%)").is_visible()
        browser.close()
    assert all(urlparse(url).scheme in {"file", "data"} for url in requests)


def test_bounded_offline_routing_matches_terminal_for_an_untimed_call(
    tmp_path: Path,
) -> None:
    snapshot = _snapshots()[0]
    snapshot.model_calls[0]["timestamp"] = None
    override = tmp_path / "prices.json"
    override.write_text(
        json.dumps(
            {
                "schema": "cli-consumption/pricing-override",
                "schema_version": 1,
                "version": "local-1",
                "currency": "USD",
                "models": {
                    PRICED_MODEL: {
                        "rates": {
                            "input": 5,
                            "output": 25,
                            "cache_read": 0.5,
                            "cache_write": 6.25,
                            "cache_write_1h": 30,
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    pricing = load_pricing(override)
    window = ExportWindow(
        since=datetime(2026, 11, 2, 9, tzinfo=UTC),
        until=datetime(2026, 11, 2, 9, 1, tzinfo=UTC),
    )
    target = "claude-opus-4-5"
    output = tmp_path / "routing.html"
    engine = create_database_engine(tmp_path / "routing.sqlite")
    try:
        ingest_snapshot(engine, snapshot)
        routing = aggregate_insights(
            engine,
            InsightsQuery(
                window=window,
                pricing=pricing,
                routing=RoutingQuery(PRICED_MODEL, target),
            ),
        ).routing
        generate_dashboard(engine, output, window=window, pricing=pricing)
    finally:
        engine.dispose()

    assert routing is not None
    assert (
        routing["priced_calls"],
        routing["unpriced_calls"],
        routing["current_cost"],
    ) == (1, 0, 0.061)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(offline=True)
        page.goto(output.as_uri())
        page.get_by_text("Routing simulation", exact=True).click()
        page.get_by_label("Source model").select_option(PRICED_MODEL)
        page.get_by_label("Target model").select_option(target)
        assert page.get_by_text("1 priced · 0 unpriced", exact=True).is_visible()
        current = page.get_by_text("Current estimate", exact=True).locator("..")
        assert current.get_by_text(
            f"${routing['current_cost']:.2f}", exact=True
        ).is_visible()
        browser.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1440, 768, 390])
def test_offline_uses_the_same_layout_composition_geometry_and_theme(
    tmp_path: Path, theme: Literal["light", "dark"], width: int
) -> None:
    layout = DashboardLayoutV1.model_validate_json(
        LAYOUT_FIXTURE.read_text(encoding="utf-8")
    )
    output = tmp_path / "layout.html"
    engine = create_database_engine(tmp_path / "layout.sqlite")
    generate_dashboard(engine, output, layout=layout, theme=theme)
    engine.dispose()

    expected = [
        {
            "height": str(widget.size.height),
            "type": widget.type,
            "width": str(widget.size.width),
            "x": str(widget.position.x),
            "y": str(widget.position.y),
        }
        for widget in sorted(
            layout.widgets,
            key=lambda widget: (
                widget.position.y,
                widget.position.x,
                widget.id,
            ),
        )
    ]

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": width, "height": 900})
        network_requests: list[str] = []
        page.on(
            "request",
            lambda request: (
                network_requests.append(request.url)
                if urlparse(request.url).scheme in {"http", "https"}
                else None
            ),
        )
        response = page.goto(output.resolve().as_uri(), wait_until="load")
        assert response is not None and response.ok
        assert page.locator("html").get_attribute("data-theme") == theme
        actual = page.locator("[data-widget-type]").evaluate_all(
            """widgets => widgets.map(widget => ({
                height: widget.getAttribute('data-size-height'),
                type: widget.getAttribute('data-widget-type'),
                width: widget.getAttribute('data-size-width'),
                x: widget.getAttribute('data-position-x'),
                y: widget.getAttribute('data-position-y'),
            }))"""
        )
        browser.close()

    assert actual == expected
    assert network_requests == []
    assert [widget["type"] for widget in actual].index("technical-work-items") < [
        widget["type"] for widget in actual
    ].index("context-pressure")


@pytest.mark.parametrize("share_safe", [False, True], ids=["detailed", "share-safe"])
def test_generated_dashboard_opens_and_interacts_without_network(
    tmp_path: Path,
    rollout_factory,
    share_safe: bool,
) -> None:
    home = tmp_path / "codex"
    rollout_factory(home)
    engine = create_database_engine(tmp_path / "usage.sqlite")
    ingest_snapshot(
        engine,
        CodexAdapter().collect(
            [("offline-machine", home)],
            [("offline-project", "/srv/work")],
        ),
    )
    ingest_snapshot(
        engine,
        Snapshot(
            provider="gemini",
            malformed_records=7,
            conversations=[
                {
                    "id": "gemini:offline-conversation",
                    "provider": "gemini",
                    "external_id": "offline-conversation",
                    "source_machine": "offline-machine",
                    "project": "offline-project",
                    "project_source": "none",
                    "started_at": "2026-08-25T11:00:00Z",
                    "ended_at": "2026-08-25T11:01:00Z",
                    "duration_seconds": 60.0,
                    "source": "synthetic",
                    "models": [],
                    "iterations": 0,
                    "model_calls": 0,
                    "tool_calls": 0,
                    "compactions": 0,
                    "event_count": 1,
                    "content_hash": "1" * 64,
                    **empty_tokens(),
                }
            ],
        ),
    )
    output = tmp_path / f"{'share-safe' if share_safe else 'detailed'}.html"
    generate_dashboard(engine, output, share_safe=share_safe)
    engine.dispose()

    html = output.read_text(encoding="utf-8")
    license_text = (
        Path(__file__)
        .parents[1]
        .joinpath("src", "cli_consumption", "MARTIAN_MONO_FONT_LICENSE.txt")
        .read_text(encoding="utf-8")
        .replace("https://", "")
        .replace("http://", "")
    )
    assert '<script id="font-license" type="text/plain">' in html
    assert "globalThis.__CLI_CONSUMPTION_THEME__=null" in html
    assert 'http-equiv="Content-Security-Policy"' in html
    assert "connect-src 'none'" in html
    assert escape(license_text, quote=False) in html
    for prohibited in (
        "secret value",
        "https://",
        "<script src",
        "<link",
        "@import",
        "fetch(",
        "XMLHttpRequest",
        "WebSocket",
        "EventSource",
        "sendBeacon",
        "import(",
    ):
        assert prohibited not in html

    network_requests: list[str] = []
    web_sockets: list[str] = []
    browser_errors: list[str] = []

    def reject_network(route: Route, request: Request) -> None:
        network_requests.append(request.url)
        route.abort()

    def record_request(request: Request) -> None:
        if urlparse(request.url).scheme in {"http", "https"}:
            network_requests.append(request.url)

    def record_web_socket(socket: WebSocket) -> None:
        web_sockets.append(socket.url)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context()
        context.route("http://**/*", reject_network)
        context.route("https://**/*", reject_network)
        context.on("request", record_request)
        page = context.new_page()
        page.on("websocket", record_web_socket)
        page.on("pageerror", lambda error: browser_errors.append(str(error)))
        page.on(
            "console",
            lambda message: (
                browser_errors.append(message.text) if message.type == "error" else None
            ),
        )

        response = page.goto(output.resolve().as_uri(), wait_until="load")
        assert response is not None
        assert urlparse(response.url).scheme == "file"
        assert response.ok
        page.wait_for_function("document.querySelectorAll('#cards .card').length >= 8")
        assert page.evaluate(
            """async () => {
                await document.fonts.ready;
                return document.fonts.check('16px "Martian Mono Variable"') &&
                    getComputedStyle(document.body).fontFamily.startsWith(
                        '"Martian Mono Variable"'
                    );
            }"""
        )
        assert page.title() == "CLI Consumption"
        title_box = page.locator(".hero h1").bounding_box()
        eyebrow_box = page.locator(".hero .eyebrow").bounding_box()
        assert title_box is not None
        assert eyebrow_box is not None
        assert eyebrow_box["x"] > title_box["x"] + title_box["width"]
        assert page.locator(".metric-card").first.evaluate(
            """card => {
                const body = getComputedStyle(document.body);
                const style = getComputedStyle(card);
                return style.backgroundColor === body.backgroundColor &&
                    style.borderTopWidth === "0px";
            }"""
        )
        assert page.locator("#provider").input_value() == ""
        assert page.locator("#conversationCount").text_content() == "2 conversations"
        assert page.locator("#table tbody tr").count() == 2
        if not share_safe:
            tools_per_turn = (
                page.locator("section:has(h2:text-is('Cohort comparison')) tbody tr")
                .first.locator("td")
                .nth(4)
            )
            assert tools_per_turn.text_content() is not None
            assert "." in (tools_per_turn.text_content() or "")
        page.locator("#provider").select_option("codex")
        assert page.locator("#provider").input_value() == "codex"
        assert page.locator("#cards .card").count() >= 8
        assert page.locator("#conversationCount").text_content() == "1 conversations"
        assert page.locator("#table tbody tr").count() == 1
        assert (
            page.locator(
                ".metric-card:has(> span:text-is('Malformed records')) strong"
            ).text_content()
            == "0"
        )

        page.locator("#period").select_option("custom")
        assert "visible" in (page.locator("#customDates").get_attribute("class") or "")
        # One bound alone is named as such; "All history" means no bound at all.
        period_label = page.locator(".headline-period b")
        custom_from = page.locator("#customDates input[type=date]").nth(0)
        custom_to = page.locator("#customDates input[type=date]").nth(1)
        assert period_label.text_content() == "All history"
        custom_to.fill("2026-08-20")
        assert period_label.text_content() == "until 20 Aug 2026"
        custom_to.fill("")
        custom_from.fill("2026-08-20")
        assert period_label.text_content() == "from 20 Aug 2026"
        # Without an end the period has no length, so nothing is compared.
        assert page.locator(".metric-delta").count() == 0
        assert page.locator(".headline-period span[title]").count() == 0
        custom_from.fill("")
        assert period_label.text_content() == "All history"

        first_theme = page.locator("html").get_attribute("data-theme")
        page.locator("#themeToggle").click()
        second_theme = page.locator("html").get_attribute("data-theme")
        assert second_theme in {"light", "dark"}
        assert second_theme != first_theme

        assert page.locator("#privacyBadge").is_visible() is share_safe
        assert page.locator("a[href], script[src], link[href]").count() == 0

        context.close()
        browser.close()

    assert network_requests == []
    assert web_sockets == []
    assert browser_errors == []


def test_offline_period_outside_the_export_names_the_dates_entered(
    tmp_path: Path,
) -> None:
    engine = create_database_engine(tmp_path / "usage.sqlite")
    ingest_snapshot(
        engine,
        Snapshot(
            provider="gemini",
            malformed_records=0,
            conversations=[
                {
                    "id": "gemini:outside-conversation",
                    "provider": "gemini",
                    "external_id": "outside-conversation",
                    "source_machine": "offline-machine",
                    "project": "offline-project",
                    "project_source": "none",
                    "started_at": "2026-08-25T11:00:00Z",
                    "ended_at": "2026-08-25T11:01:00Z",
                    "duration_seconds": 60.0,
                    "source": "synthetic",
                    "models": [],
                    "iterations": 0,
                    "model_calls": 0,
                    "tool_calls": 0,
                    "compactions": 0,
                    "event_count": 1,
                    "content_hash": "2" * 64,
                    **empty_tokens(),
                },
                {
                    "id": "gemini:open-conversation",
                    "provider": "gemini",
                    "external_id": "open-conversation",
                    "source_machine": "offline-machine",
                    "project": "offline-project",
                    "project_source": "none",
                    "started_at": "2026-08-20T11:00:00Z",
                    "ended_at": None,
                    "duration_seconds": None,
                    "source": "synthetic",
                    "models": [],
                    "iterations": 0,
                    "model_calls": 0,
                    "tool_calls": 0,
                    "compactions": 0,
                    "event_count": 1,
                    "content_hash": "3" * 64,
                    **empty_tokens(),
                },
            ],
        ),
    )
    output = tmp_path / "bounded.html"
    generate_dashboard(
        engine,
        output,
        window=ExportWindow(
            since=datetime(2026, 8, 1, tzinfo=UTC),
            until=datetime(2026, 8, 31, tzinfo=UTC),
        ),
    )
    engine.dispose()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(output.resolve().as_uri(), wait_until="load")
        page.wait_for_function("document.querySelectorAll('#cards .card').length >= 8")
        page.locator("#period").select_option("custom")
        period_label = page.locator(".headline-period b")
        custom_from = page.locator("#customDates input[type=date]").nth(0)
        custom_to = page.locator("#customDates input[type=date]").nth(1)
        export_span = "outside the export (1 Aug \u2013 30 Aug 2026)"
        # After the export: the start entered is kept, never an invented last day.
        custom_from.fill("2026-09-10")
        assert period_label.text_content() == f"from 10 Sep 2026, {export_span}"
        assert page.locator("#conversationCount").text_content() == "0 conversations"
        assert page.locator(".metric-delta").count() == 0
        # Before the export: the end entered is kept, never a one-day period.
        custom_from.fill("")
        custom_to.fill("2026-07-10")
        assert period_label.text_content() == f"until 10 Jul 2026, {export_span}"
        assert page.locator("#conversationCount").text_content() == "0 conversations"
        # Both bounds outside the export keep both dates.
        custom_from.fill("2026-07-01")
        assert period_label.text_content() == f"1 Jul \u2013 10 Jul 2026, {export_span}"
        # A start after the end is named, never shrunk to one of its days.
        custom_from.fill("2026-08-24")
        custom_to.fill("2026-08-20")
        assert period_label.text_content() == (
            "from 24 Aug 2026 to 20 Aug 2026: the start is after the end"
        )
        assert page.locator("#conversationCount").text_content() == "0 conversations"
        # A start inside the export after its latest activity is covered: it runs
        # to the export's end without "outside", and keeps only the conversation
        # still open there.
        custom_to.fill("")
        custom_from.fill("2026-08-28")
        assert period_label.text_content() == "28 Aug \u2013 30 Aug 2026 · 3 d"
        assert page.locator("#conversationCount").text_content() == "1 conversations"
        custom_from.fill("2026-07-01")
        custom_to.fill("2026-07-10")
        # A period that overlaps the export is clipped to it as before.
        custom_to.fill("2026-08-25")
        assert period_label.text_content() == "1 Aug \u2013 25 Aug 2026 · 25 d"
        assert page.locator("#conversationCount").text_content() == "2 conversations"
        # A conversation still open is not selected by a period after the export.
        custom_to.fill("")
        custom_from.fill("2026-09-10")
        assert page.locator("#conversationCount").text_content() == "0 conversations"
        browser.close()
