from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from click.utils import strip_ansi
from sqlalchemy import inspect, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.schema import CreateSchema, DropSchema
from typer.testing import CliRunner

from cli_consumption.adapters import claude_code_analytics as analytics
from cli_consumption.cli import app
from cli_consumption.retention import retain_before
from cli_consumption.schema import downgrade_database, verify_current_database_schema
from cli_consumption.snapshot_extraction import extract_snapshots
from cli_consumption.storage import (
    VendorClaudeCodeDaily,
    VendorClaudeCodeOrganization,
    create_database_engine,
    initialize_database,
)
from cli_consumption.vendor_analytics import (
    VendorAnalyticsError,
    read_claude_code_day,
    save_claude_code_day,
)

DAY = date(2026, 11, 12)
ADMIN = "sk-ant-admin01-synthetic-analytics-secret-canary"
IDENTITY_KEY = "identity-canary" * 4
EMAIL = "Synthetic.User@example.test"
KEY_NAME = "discarded-api-actor-name"
ORG = "53598cba-42ac-4fd8-89eb-b8ea9ba46bb7"
OTHER_ORG = "53598cba-42ac-4fd8-89eb-b8ea9ba46bb8"
CURSOR = "opaque+/cursor=="
MODEL = "claude-sonnet-5"
RUNNER = CliRunner()


def _record() -> dict[str, Any]:
    return {
        "date": f"{DAY}T00:00:00Z",
        "actor": {"type": "user_actor", "email_address": EMAIL},
        "organization_id": ORG,
        "customer_type": "api",
        "terminal_type": "discarded-terminal",
        "subscription_type": None,
        "is_remote": False,
        "core_metrics": {
            "num_sessions": 2,
            "lines_of_code": {"added": 16, "removed": 3},
            "commits_by_claude_code": 4,
            "pull_requests_by_claude_code": 1,
        },
        "tool_actions": {"edit_tool": {"accepted": 5, "rejected": 2}},
        "model_breakdown": [
            {
                "model": MODEL,
                "tokens": {
                    "input": 12,
                    "output": 8,
                    "cache_read": 3,
                    "cache_creation": 5,
                },
                "estimated_cost": {"currency": "USD", "amount": 1.2345},
            }
        ],
    }


def _page(*rows: dict[str, Any], cursor: str | None = None) -> dict[str, Any]:
    return {"data": list(rows), "has_more": cursor is not None, "next_page": cursor}


def _mock_pages(*pages: httpx.Response | dict[str, Any]) -> httpx.MockTransport:
    iterator = iter(pages)

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.copy_with(query=None) == httpx.URL(analytics.ENDPOINT)
        assert request.url.params["starting_at"] == DAY.isoformat()
        assert request.url.params["limit"] == str(analytics.PAGE_SIZE)
        assert request.headers["x-api-key"] == ADMIN
        assert request.headers["anthropic-version"] == analytics.API_VERSION
        assert request.headers["accept-encoding"] == "identity"
        assert "cookie" not in request.headers
        logging.getLogger("httpcore.http11").debug("%s", ADMIN)
        page = next(iterator)
        if isinstance(page, httpx.Response):
            return page
        return httpx.Response(200, json=page)

    return httpx.MockTransport(serve)


def _fetch(*pages: httpx.Response | dict[str, Any]) -> analytics.DailyAnalytics:
    return asyncio.run(
        analytics.fetch_daily_analytics(DAY, ADMIN, transport=_mock_pages(*pages))
    )


@pytest.fixture(params=["sqlite", "postgresql"])
def database(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Engine]:
    if request.param == "sqlite":
        engine = create_database_engine(tmp_path / "vendor.sqlite")
        try:
            yield engine
        finally:
            engine.dispose()
        return

    url = os.environ.get("TEST_POSTGRESQL_URL")
    if url is None:
        pytest.skip("TEST_POSTGRESQL_URL is not configured")
    schema = f"analytics_test_{uuid4().hex}"
    admin_engine = create_database_engine(url)
    with admin_engine.begin() as connection:
        connection.execute(CreateSchema(schema))
    engine = create_database_engine(
        make_url(url)
        .update_query_dict({"options": f"-csearch_path={schema}"})
        .render_as_string(hide_password=False)
    )
    try:
        yield engine
    finally:
        engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
        admin_engine.dispose()


def _install_transport(
    monkeypatch: pytest.MonkeyPatch, transport: httpx.MockTransport
) -> None:
    real_fetch = analytics.fetch_daily_analytics

    async def fetch(*args: Any, **kwargs: Any) -> analytics.DailyAnalytics:
        return await real_fetch(*args, **kwargs, transport=transport)

    monkeypatch.setattr(analytics, "fetch_daily_analytics", fetch)


def test_cli_import_failure_replay_and_privacy(
    tmp_path: Path,
    database: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("ANTHROPIC_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("CLI_CONSUMPTION_IDENTITY_KEY", IDENTITY_KEY)
    monkeypatch.setenv(
        "CLI_CONSUMPTION_DATABASE", database.url.render_as_string(hide_password=False)
    )
    caplog.set_level(logging.DEBUG, logger="httpcore.http11")
    caplog.set_level(logging.DEBUG, logger="httpx")
    args = ["claude-code-analytics", "import", "--day", str(DAY)]
    show = ["claude-code-analytics", "show", "--day", str(DAY)]
    record = _record()
    other = _record() | {
        "actor": {"type": "api_actor", "api_key_name": KEY_NAME},
        "terminal_type": "other-terminal",
    }
    followup = _record() | {"terminal_type": "client-two"}
    pages = [_page(record, followup, cursor=CURSOR), _page(other)]

    def import_report(*options: str) -> None:
        with monkeypatch.context() as patch:
            _install_transport(patch, _mock_pages(*pages))
            imported = RUNNER.invoke(app, [*args, *options])
        assert imported.exit_code == 0, imported.output
        assert "Anthropic vendor data" in imported.output

    import_report()
    original = read_claude_code_day(database, DAY, include_identity=True)
    assert original["totals"] == {
        "core": {
            "sessions": 6,
            "lines_added": 48,
            "lines_removed": 9,
            "commits": 12,
            "pull_requests": 3,
        },
        "tools": {"edit_tool": {"accepted": 15, "rejected": 6}},
        "models": {
            MODEL: {
                "input_tokens": 36,
                "output_tokens": 24,
                "cache_read_tokens": 9,
                "cache_creation_tokens": 15,
                "estimated_cost_microusd": 37035,
            }
        },
    }
    assert "identities" not in original

    with monkeypatch.context() as patch:
        _install_transport(
            patch, _mock_pages(*pages[:1], httpx.Response(503, text=ADMIN))
        )
        failed = RUNNER.invoke(app, [*args, "--identity", "--raw-identity"])
        assert failed.exit_code == 1
        assert failed.output.strip() == "analytics_http_error"
        assert read_claude_code_day(database, DAY, include_identity=True) == original

    for rejected, code in [
        (_page(), "analytics_unverified_empty_report"),
        (
            _page(record | {"organization_id": OTHER_ORG}),
            "analytics_organization_mismatch",
        ),
    ]:
        with monkeypatch.context() as patch:
            _install_transport(patch, _mock_pages(rejected))
            failed = RUNNER.invoke(app, args)
        assert failed.exit_code == 1
        assert failed.output.strip() == code
        assert read_claude_code_day(database, DAY, include_identity=True) == original

    import_report("--identity")
    expected = hmac.new(
        IDENTITY_KEY.encode(),
        f"claude-code-analytics\0{ORG}\0{EMAIL.lower()}".encode(),
        hashlib.sha256,
    ).hexdigest()
    pseudonymous = read_claude_code_day(database, DAY, include_identity=True)
    pseudonyms = pseudonymous["identities"]
    assert isinstance(pseudonyms, dict)
    assert pseudonyms["mode"] == "hmac"
    assert list(pseudonyms["users"]) == [f"hmac-sha256:{expected}"]
    assert EMAIL not in json.dumps(pseudonymous)

    import_report("--identity", "--raw-identity")
    personal = RUNNER.invoke(app, [*show, "--include-identity"])
    assert personal.exit_code == 0, personal.output
    identities = json.loads(personal.output)["identities"]
    assert identities["mode"] == "raw"
    assert set(identities["users"]) == {EMAIL}
    assert identities["users"][EMAIL]["core"]["sessions"] == 4
    for flags in [[], ["--include-identity", "--share-safe"]]:
        public = RUNNER.invoke(app, [*show, *flags])
        assert public.exit_code == 0, public.output
        assert json.loads(public.output) == original

    with database.connect() as connection:
        verify_current_database_schema(connection)
        rows = connection.execute(select(VendorClaudeCodeDaily.__table__)).all()
        organization = connection.scalar(
            select(VendorClaudeCodeOrganization.fingerprint)
        )
        assert len(rows) == 1
        assert connection.scalar(text("SELECT count(*) FROM conversations")) == 0
    assert (
        organization == hashlib.sha256(f"anthropic-console\0{ORG}".encode()).hexdigest()
    )
    for private in [ADMIN, IDENTITY_KEY, KEY_NAME, ORG, CURSOR, "discarded-terminal"]:
        assert private not in repr(rows) + caplog.text + personal.output
    assert EMAIL not in caplog.text

    if database.dialect.name == "sqlite":
        sqlite_path = Path(str(database.url.database))
        assert ADMIN.encode() not in sqlite_path.read_bytes()
        assert not extract_snapshots(sqlite_path)
    for flags in [["--csv"], ["--share-safe"]]:
        output = tmp_path / flags[0][2:]
        exported = RUNNER.invoke(app, ["export", "--output", str(output), *flags])
        assert exported.exit_code == 0, exported.output
        for path in output.iterdir():
            data = path.read_text()
            assert ADMIN not in data
            assert EMAIL not in data
            assert KEY_NAME not in data

    import_report()
    assert read_claude_code_day(database, DAY, include_identity=True) == original
    cutoff = datetime(2026, 11, 13, tzinfo=UTC)
    assert retain_before(database, cutoff).vendor_claude_code_days == 1
    assert read_claude_code_day(database, DAY) == original
    assert retain_before(database, cutoff, apply=True).vendor_claude_code_days == 1
    assert read_claude_code_day(database, DAY)["totals"] is None
    with monkeypatch.context() as patch:
        _install_transport(
            patch, _mock_pages(_page(record | {"organization_id": OTHER_ORG}))
        )
        failed = RUNNER.invoke(app, args)
    assert failed.output.strip() == "analytics_organization_mismatch"


def test_migration_adopts_0017_and_round_trips(database: Engine) -> None:
    initialize_database(database)
    downgrade_database(database, "0017")
    with database.begin() as connection:
        assert "vendor_claude_code_daily" not in inspect(connection).get_table_names()
        connection.execute(text("DROP TABLE alembic_version"))
    initialize_database(database)
    with database.connect() as connection:
        verify_current_database_schema(connection)
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version")) == "0018"
        )


def test_opaque_cursor_is_passed_without_cookie_or_redirect() -> None:
    requests: list[httpx.Request] = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                200,
                json=_page(_record(), cursor=CURSOR),
                headers={"set-cookie": f"key={ADMIN}"},
            )
        return httpx.Response(
            302, headers={"location": "https://redirect.example.test/"}
        )

    with pytest.raises(analytics.AnalyticsImportError, match="analytics_http_error"):
        asyncio.run(
            analytics.fetch_daily_analytics(
                DAY, ADMIN, transport=httpx.MockTransport(serve)
            )
        )
    assert len(requests) == 2
    assert "page" not in requests[0].url.params
    assert requests[1].url.params["page"] == CURSOR
    assert "cookie" not in requests[1].headers


def test_empty_day_and_missing_day_are_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "empty-report.sqlite"
    monkeypatch.setenv("CLI_CONSUMPTION_DATABASE", str(path))
    monkeypatch.setenv("ANTHROPIC_ADMIN_KEY", ADMIN)
    show = ["claude-code-analytics", "show", "--day", str(DAY)]
    missing = RUNNER.invoke(app, show)
    assert missing.exit_code != 0
    assert not path.exists()

    args = ["claude-code-analytics", "import", "--day", str(DAY)]
    with monkeypatch.context() as patch:
        _install_transport(patch, _mock_pages(_page()))
        result = RUNNER.invoke(app, args)
        assert result.exit_code == 0, result.output
    report = RUNNER.invoke(app, show)
    assert report.exit_code == 0, report.output
    assert json.loads(report.output)["totals"] == {
        "core": {},
        "tools": {},
        "models": {},
    }


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (_page() | {"has_more": True}, "analytics_invalid_pagination"),
        (_page(cursor=CURSOR), "analytics_invalid_pagination"),
        (_page(cursor=CURSOR) | {"has_more": False}, "analytics_invalid_pagination"),
        (_page(cursor=ADMIN), "analytics_invalid_pagination"),
        (_page() | {"has_more": 0}, "analytics_invalid_response"),
        (_page() | {"raw_event": ADMIN}, "analytics_invalid_response"),
        (
            _page(_record() | {"date": "2026-11-13T00:00:00Z"}),
            "analytics_invalid_response",
        ),
        (
            _page(_record() | {"actor": {"type": "api_actor", "api_key_name": 5}}),
            "analytics_invalid_response",
        ),
        (
            _page(_record() | {"model_breakdown": [{"model": ADMIN}]}),
            "analytics_invalid_response",
        ),
        (
            _page(
                _record() | {"tool_actions": {ADMIN: {"accepted": 1, "rejected": 0}}}
            ),
            "analytics_invalid_response",
        ),
        (
            _page(
                _record()
                | {"tool_actions": {"edit_tool": {"accepted": True, "rejected": 0}}}
            ),
            "analytics_invalid_response",
        ),
        (
            _page(
                _record()
                | {"tool_actions": {"edit_tool": {"accepted": 10**13, "rejected": 0}}}
            ),
            "analytics_invalid_response",
        ),
        (
            _page(
                _record()
                | {"tool_actions": {"edit_tool": {"accepted": -1, "rejected": 0}}}
            ),
            "analytics_invalid_response",
        ),
        (
            httpx.Response(200, content=b'{"has_more":true,"has_more":false}'),
            "analytics_invalid_response",
        ),
        (httpx.Response(200, content=b'{"data":[NaN]}'), "analytics_invalid_response"),
        (
            httpx.Response(200, content=b'{"data":[1e9999999999999999999999999]}'),
            "analytics_invalid_response",
        ),
        (httpx.Response(200, content=b"[" * 10_000), "analytics_invalid_response"),
        (
            httpx.Response(200, headers={"content-encoding": "deflate"}, content=b""),
            "analytics_invalid_response",
        ),
    ],
)
def test_rejects_malformed_response(
    body: dict[str, Any] | httpx.Response, error: str
) -> None:
    with pytest.raises(analytics.AnalyticsImportError, match=f"^{error}$"):
        _fetch(body)


@pytest.mark.parametrize("amount", [1e-300, -1, 10**7 + 1, "1.25", True])
def test_cost_requires_a_bounded_number_exact_to_a_microdollar(amount: object) -> None:
    record = _record()
    record["model_breakdown"][0]["estimated_cost"]["amount"] = amount
    with pytest.raises(
        analytics.AnalyticsImportError, match=r"^analytics_invalid_response$"
    ):
        _fetch(_page(record))


def test_bounds_pagination_and_body(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(
        analytics.AnalyticsImportError, match="analytics_invalid_pagination"
    ):
        _fetch(
            _page(_record(), cursor=CURSOR),
            _page(_record() | {"terminal_type": "client-two"}, cursor=CURSOR),
        )
    with pytest.raises(
        analytics.AnalyticsImportError, match="analytics_invalid_response"
    ):
        _fetch(
            _page(_record(), cursor=CURSOR),
            _page(_record() | {"organization_id": OTHER_ORG}),
        )
    monkeypatch.setattr(analytics, "MAX_PAGES", 1)
    with pytest.raises(
        analytics.AnalyticsImportError, match="analytics_response_limit"
    ):
        _fetch(_page(_record(), cursor=CURSOR))
    monkeypatch.setattr(analytics, "MAX_PAGE_BYTES", 16)
    with pytest.raises(
        analytics.AnalyticsImportError, match="analytics_response_limit"
    ):
        _fetch(_page())


@pytest.mark.parametrize("email", [EMAIL, "Synthetic.User@EXAMPLE.TEST"])
def test_rejects_replayed_user_row_even_with_a_new_cursor(email: str) -> None:
    record = _record()
    replay = record | {"actor": {"type": "user_actor", "email_address": email}}
    with pytest.raises(
        analytics.AnalyticsImportError, match=r"^analytics_invalid_pagination$"
    ):
        _fetch(_page(record, cursor=CURSOR), _page(replay, cursor="new-cursor"))


def test_rejects_empty_terminal_page_after_a_cursor() -> None:
    with pytest.raises(
        analytics.AnalyticsImportError, match=r"^analytics_invalid_pagination$"
    ):
        _fetch(_page(_record(), cursor=CURSOR), _page())


def test_unknown_model_labels_are_merged_and_discarded(database: Engine) -> None:
    record = _record()
    common = record["model_breakdown"][0]
    record["model_breakdown"] += [
        common | {"model": "claude-private-build-key"},
        common | {"model": "claude-private-email-label"},
    ]
    initialize_database(database)
    save_claude_code_day(database, DAY, _fetch(_page(record)))
    output = read_claude_code_day(database, DAY)
    totals = output["totals"]
    assert isinstance(totals, dict)
    models = totals["models"]
    assert isinstance(models, dict)
    assert set(models) == {MODEL, "other"}
    assert models["other"]["input_tokens"] == 2 * models[MODEL]["input_tokens"]


def test_competing_first_imports_cannot_mix_organizations(database: Engine) -> None:
    initialize_database(database)
    first = _fetch(_page(_record()))
    second = _fetch(_page(_record() | {"organization_id": OTHER_ORG}))

    def store(report: analytics.DailyAnalytics) -> str:
        try:
            save_claude_code_day(database, DAY, report)
        except VendorAnalyticsError as error:
            return str(error)
        return "saved"

    with ThreadPoolExecutor(2) as workers:
        assert sorted(workers.map(store, [first, second])) == [
            "analytics_organization_mismatch",
            "saved",
        ]


def test_raw_email_allows_an_idna_top_level_domain() -> None:
    email = "user@domain.xn--p1ai"
    record = _record() | {"actor": {"type": "user_actor", "email_address": email}}
    report = asyncio.run(
        analytics.fetch_daily_analytics(
            DAY, ADMIN, identity_mode="raw", transport=_mock_pages(_page(record))
        )
    )
    assert report.identities is not None
    users = report.identities["users"]
    assert isinstance(users, dict)
    assert list(users) == [email]


def test_error_and_secret_are_never_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    async def timeout(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(10)
        pytest.fail("the total deadline must interrupt the request")

    monkeypatch.setattr(analytics, "REPORT_TIMEOUT", 0.01)
    with pytest.raises(
        analytics.AnalyticsImportError, match=r"^analytics_request_failed$"
    ):
        asyncio.run(
            analytics.fetch_daily_analytics(
                DAY, ADMIN, transport=httpx.MockTransport(timeout)
            )
        )
    monkeypatch.delenv("ANTHROPIC_ADMIN_KEY", raising=False)
    no_key = RUNNER.invoke(app, ["claude-code-analytics", "import"])
    assert no_key.exit_code == 1
    assert no_key.output.strip() == "analytics_invalid_admin_key"
    monkeypatch.setenv("ANTHROPIC_ADMIN_KEY", ADMIN)
    monkeypatch.delenv("CLI_CONSUMPTION_IDENTITY_KEY", raising=False)
    no_identity_key = RUNNER.invoke(
        app, ["claude-code-analytics", "import", "--identity"]
    )
    assert no_identity_key.exit_code == 1
    assert no_identity_key.output.strip() == "analytics_invalid_identity_key"
    invalid_mode = RUNNER.invoke(
        app,
        ["claude-code-analytics", "import", "--raw-identity"],
        env={"COLUMNS": "100", "NO_COLOR": "1"},
    )
    assert invalid_mode.exit_code == 2
    diagnostic = " ".join(strip_ansi(invalid_mode.output).split())
    assert "--raw-identity requires --identity" in diagnostic
    for result in [no_key, no_identity_key, invalid_mode]:
        assert ADMIN not in result.output
