from __future__ import annotations

import asyncio
import builtins
import gzip
import json
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_urlsafe
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from google.protobuf.json_format import MessageToJson
from google.rpc.status_pb2 import Status
from httpx import ASGITransport, AsyncClient
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
)
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
    ExportMetricsServiceResponse,
)
from sqlalchemy import MetaData, event, inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DatabaseSession
from storage_helpers import postgresql_engine

from cli_consumption import otlp, otlp_storage
from cli_consumption.api import create_app
from cli_consumption.retention import retain_before
from cli_consumption.schema import downgrade_database, upgrade_database
from cli_consumption.storage import (
    GitCommit,
    MissingOptionalDependencyError,
    StatuslineQuotaObservation,
    create_database_engine,
)

SESSION = "b0200c80-53e7-437c-ab64-7b98d45beb1b"
OTHER = "b0200c80-53e7-437c-ab64-7b98d45beb1c"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
NOW_NS = int(NOW.timestamp()) * otlp.NANOSECOND
START = NOW_NS - 10 * otlp.NANOSECOND
METRICS_CREDENTIAL = token_urlsafe()
READ_CREDENTIAL = token_urlsafe()
METRICS = {"Authorization": f"Bearer {METRICS_CREDENTIAL}"}
READ = {"Authorization": f"Bearer {READ_CREDENTIAL}"}
PROTO = {"Content-Type": "application/x-protobuf"}
CANARY = "synthetic_canary_secret_never_store"
EMAIL = "Example.Otlp@example.test"


def attribute(container: Any, key: str, value: str) -> None:
    container.attributes.add(key=key).value.string_value = value


def request(
    *,
    name: str = "claude_code.token.usage",
    kind: str = "input",
    session: str | None = SESSION,
    session_location: str = "point",
    session_key: str = "session.id",
    start: int = START,
    end: int = START + 1,
    value: int = 7,
    cumulative: bool = True,
    histogram: bool = False,
) -> tuple[ExportMetricsServiceRequest, Any]:
    message = ExportMetricsServiceRequest()
    resource = message.resource_metrics.add()
    metric = resource.scope_metrics.add().metrics.add(name=name)
    temporality = 2 if cumulative else 1
    if histogram:
        metric.histogram.aggregation_temporality = temporality
        point = metric.histogram.data_points.add(
            start_time_unix_nano=start,
            time_unix_nano=end,
            count=1,
            sum=value,
        )
    else:
        metric.sum.aggregation_temporality = temporality
        metric.sum.is_monotonic = True
        point = metric.sum.data_points.add(
            start_time_unix_nano=start,
            time_unix_nano=end,
            as_int=value,
        )
    if kind:
        attribute(point, "token_type" if histogram else "type", kind)
    if session is not None:
        attribute(
            resource.resource if session_location == "resource" else point,
            session_key,
            session,
        )
    return message, point


def post(client: TestClient, message: ExportMetricsServiceRequest, rejected: int = 0):
    response = client.post(
        "/v1/metrics", content=message.SerializeToString(), headers=METRICS | PROTO
    )
    assert response.status_code == 200, response.text
    result = ExportMetricsServiceResponse.FromString(response.content)
    assert result.partial_success.rejected_data_points == rejected
    return response


def summary(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/v1/reporting/otlp", headers=READ)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture(autouse=True)
def freeze_otlp_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(otlp, "time", SimpleNamespace(time_ns=lambda: NOW_NS))
    monkeypatch.setattr(otlp_storage, "time", lambda: NOW_NS // otlp.NANOSECOND)


@pytest.fixture
def sqlite(tmp_path: Path) -> Iterator[Engine]:
    engine = create_database_engine(tmp_path / "otlp.sqlite")
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def client(sqlite: Engine) -> Iterator[TestClient]:
    with TestClient(
        create_app(
            sqlite,
            "synthetic-ingest",
            read_token=READ_CREDENTIAL,
            metrics_token=METRICS_CREDENTIAL,
        )
    ) as client:
        yield client


def test_otlp_scope_disabled_and_cross_permission(sqlite: Engine, client: TestClient):
    message = request()[0].SerializeToString()
    with TestClient(create_app(sqlite)) as disabled:
        assert (
            disabled.post("/v1/metrics", content=message, headers=PROTO).status_code
            == 404
        )
    for headers, code in (
        ({}, 401),
        ({"Authorization": "Bearer invalid"}, 401),
        (READ, 403),
        ({"Authorization": "Bearer synthetic-ingest"}, 403),
    ):
        result = client.post(
            "/v1/metrics",
            content=message,
            headers=PROTO | headers,
        )
        assert result.status_code == code
        assert result.headers["content-type"] == PROTO["Content-Type"]
        assert Status.FromString(result.content).message in {
            "authentication_required",
            "authorization_denied",
        }
    assert client.get("/api/v1/reporting/otlp", headers=METRICS).status_code == 403
    assert client.post("/api/v1/snapshots", json={}, headers=METRICS).status_code == 403
    with pytest.raises(ValueError, match="credential"):
        create_app(sqlite, METRICS_CREDENTIAL, metrics_token=METRICS_CREDENTIAL)


@pytest.mark.parametrize("postgresql", [False, True])
def test_intervals_concurrency_retention_and_downgrade(
    sqlite: Engine,
    postgresql: bool,
) -> None:
    if postgresql:
        with postgresql_engine() as engine:
            _interval_round_trip(engine)
    else:
        _interval_round_trip(sqlite)


def _interval_round_trip(engine: Engine) -> None:
    def identified_request(**kwargs: Any) -> tuple[ExportMetricsServiceRequest, Any]:
        message, point = request(**kwargs)
        attribute(point, "user.email", EMAIL)
        return message, point

    upgrade_database(engine)
    downgrade_database(engine, "0014")
    assert "metric_series" not in inspect(engine).get_table_names()
    with DatabaseSession(engine) as transaction, transaction.begin():
        transaction.add(
            StatuslineQuotaObservation(
                minute="2026-01-01T00:00:00.000000Z",
                window="5h",
                observed_at="2026-01-01T00:00:01.000000Z",
                used_percent=25.0,
                resets_at="2026-01-01T05:00:00.000000Z",
            )
        )
    # An exact versionless 0014 can upgrade without dropping quota observations.
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE alembic_version"))
    with TestClient(
        create_app(
            engine,
            read_token=READ_CREDENTIAL,
            metrics_token=METRICS_CREDENTIAL,
            metrics_identity="raw",
        )
    ) as client:
        with DatabaseSession(engine) as transaction:
            assert (
                transaction.scalar(select(StatuslineQuotaObservation.used_percent))
                == 25.0
            )
        first, _ = identified_request(value=11)
        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(lambda _: post(client, first), range(4)))
        post(client, identified_request(end=START + 3, value=20)[0])
        post(client, identified_request(end=START + 2, value=12)[0])
        post(client, identified_request(end=START + 4, value=1)[0], rejected=1)
        post(client, identified_request(start=START + 3, end=START + 5, value=2)[0])
        delta = identified_request(
            start=START + 5, end=START + 6, value=3, cumulative=False
        )[0]
        post(client, delta)
        post(client, delta)
        post(
            client,
            identified_request(
                start=START + 5,
                end=START + 6,
                value=9,
                cumulative=False,
            )[0],
            rejected=1,
        )
        post(
            client,
            identified_request(
                start=START + 4,
                end=START + 7,
                value=8,
                cumulative=False,
            )[0],
            rejected=1,
        )
        # An unknown-start reset is a baseline even if it arrives after the
        # first nonzero cumulative interval from the restarted exporter.
        assert summary(client)["total_tokens"] == 25
        post(client, identified_request(start=START + 7, end=START + 8, value=108)[0])
        post(client, identified_request(start=START + 7, end=START + 7, value=100)[0])
        post(client, identified_request(start=START + 7, end=START + 7, value=100)[0])
        post(
            client,
            identified_request(start=START + 7, end=START + 7, value=101)[0],
            rejected=1,
        )
        assert summary(client)["total_tokens"] == 33
        assert retain_before(engine, NOW).metric_intervals == 4
        assert retain_before(engine, NOW, apply=True).metric_intervals == 4
        assert summary(client)["total_tokens"] == 0
        post(client, first, rejected=1)
        with engine.connect() as connection:
            assert (
                connection.scalar(text("SELECT COUNT(*) FROM metric_identities")) == 0
            )
            assert connection.scalar(text("SELECT COUNT(*) FROM metric_series")) == 0


def test_late_file_match_by_provider_and_native_metrics(
    sqlite: Engine,
    client: TestClient,
    rollout_factory: Any,
    tmp_path: Path,
) -> None:
    from cli_consumption.adapters.codex import CodexAdapter
    from cli_consumption.storage import ingest_snapshot

    post(
        client,
        request(
            name="codex.turn.token_usage",
            session_key="conversation.id",
            kind="total",
            histogram=True,
        )[0],
    )
    codex, point = request(
        name="codex.turn.token_usage",
        session=None,
        kind="total",
        histogram=True,
        value=200,
    )
    attribute(point, "tmp_mem_enabled", "false")
    attribute(point, "model", "gpt-5.6")
    attribute(codex.resource_metrics[0].resource, "os", "Debian")
    post(client, codex)
    cost, point = request(
        name="codex.turn.cost_microusd",
        session_key="conversation.id",
        kind="",
        value=100,
    )
    attribute(point, "turn.id", OTHER)
    attribute(point, "turn.interrupted", "false")
    post(client, cost)
    gemini, point = request(
        name="gemini_cli.token.usage",
        session_location="resource",
        value=15,
    )
    attribute(point, "session.id", SESSION)
    attribute(point, "installation.id", OTHER)
    point.attributes.add(key="interactive").value.bool_value = True
    attribute(point, "auth_type", "oauth")
    post(client, gemini)
    post(client, request(name="gemini_cli.token.usage", kind="tool", value=3)[0])
    post(client, request(name="gemini_cli.token.usage", kind="cache", value=4)[0])
    post(client, request(session=OTHER, value=30)[0])
    post(client, request(name="claude_code.commit.count", kind="", value=4)[0])
    post(
        client,
        request(name="claude_code.lines_of_code.count", kind="added", value=9)[0],
    )
    with DatabaseSession(sqlite) as transaction, transaction.begin():
        transaction.add(
            GitCommit(
                project="repository",
                fingerprint="a" * 32,
                committed_at="2026-01-01T00:00:00.000000Z",
                additions=90,
                deletions=0,
                files_changed=1,
            )
        )
    assert summary(client)["total_tokens"] == 255

    codex_root = tmp_path / "codex"
    rollout_factory(codex_root, conversation_id=SESSION)
    snapshot = CodexAdapter().collect([("test-host", codex_root)])
    ingest_snapshot(sqlite, snapshot)
    data = summary(client)
    assert data["file_tokens"] == 120
    assert data["total_tokens"] == 168
    assert data["otlp_tokens_with_unknown_overlap"] == {"codex": {"total_tokens": 200}}
    assert data["otlp_activity"] == {
        "claude": {"commits": 4, "lines_added": 9},
        "codex": {"cost_microusd": 100},
    }


def test_gzip_and_json_partial_success_privacy(
    sqlite: Engine, client: TestClient, caplog
):
    valid, point = request()
    attribute(point, "user.email", EMAIL)
    attribute(point, "user.account_uuid", CANARY * 100)
    poisoned, point = request(session=OTHER)
    attribute(point, "user_prompt", CANARY)
    attribute(point, "CLI_CONSUMPTION_TEST_ENV", CANARY)
    valid.resource_metrics.extend(poisoned.resource_metrics)
    valid.resource_metrics.extend(request(name=CANARY)[0].resource_metrics)
    response = client.post(
        "/v1/metrics",
        content=gzip.compress(MessageToJson(valid).encode()),
        headers=METRICS
        | {"Content-Type": "application/json", "Content-Encoding": "gzip"},
    )
    assert response.status_code == 200
    assert response.json()["partialSuccess"]["rejectedDataPoints"] == "2"
    assert summary(client)["total_tokens"] == 7
    assert CANARY not in response.text + caplog.text
    with sqlite.connect() as connection:
        assert connection.scalar(text("SELECT COUNT(*) FROM metric_identities")) == 0
        assert connection.scalar(text("SELECT COUNT(*) FROM metric_intervals")) == 1
    database = sqlite.url.database
    assert database is not None
    content = Path(database).read_bytes()
    assert CANARY.encode() not in content
    assert EMAIL.encode() not in content
    assert SESSION.encode() not in content
    assert b"CLI_CONSUMPTION_TEST_ENV" not in content


@pytest.mark.parametrize("mode,prefix", [("hmac", "hmac-sha256:"), ("raw", "raw:")])
def test_opt_in_identity_dimension(sqlite: Engine, mode: str, prefix: str):
    key = "synthetic test key with more than 32 bytes"
    with TestClient(
        create_app(
            sqlite,
            metrics_token=METRICS_CREDENTIAL,
            read_token=READ_CREDENTIAL,
            metrics_identity=mode,
            identity_key=key,
        )
    ) as client:
        message, point = request()
        attribute(point, "user.email", EMAIL)
        attribute(point, "user.account_uuid", SESSION)
        attribute(point, "organization.id", OTHER)
        post(client, message)
        shared = client.post(
            "/api/v1/reporting/dashboard",
            json={
                "version": 1,
                "profile": "share-safe",
                "window": {
                    "since": "2026-01-01T00:00:00Z",
                    "until": "2026-02-01T00:00:00Z",
                },
                "filters": {
                    "providers": [],
                    "machines": [],
                    "projects": [],
                    "models": [],
                },
            },
            headers=READ,
        )
        assert shared.status_code == 200
        data = json.dumps(summary(client)) + shared.text
        for value in (EMAIL.lower(), SESSION, OTHER):
            assert value not in data
        with sqlite.connect() as connection:
            identities = dict(
                connection.execute(text("SELECT kind, value FROM metric_identities"))
                .tuples()
                .all()
            )
        assert len(identities) == 3
        assert all(value.startswith(prefix) for value in identities.values())
        if mode == "raw":
            assert identities["user.email"] == "raw:" + EMAIL.lower()
        else:
            assert all(len(value) == len(prefix) + 64 for value in identities.values())
            assert EMAIL.lower() not in str(identities)


def test_wrong_signals_and_malformed_wire_are_refused(client: TestClient, caplog):
    logs = ExportLogsServiceRequest()
    log = (
        logs.resource_logs.add()
        .scope_logs.add()
        .log_records.add(
            time_unix_nano=START,
        )
    )
    log.body.string_value = CANARY
    for path in ("/v1/logs", "/v1/traces"):
        assert (
            client.post(
                path, content=logs.SerializeToString(), headers=METRICS | PROTO
            ).status_code
            == 404
        )
    cases = (
        (logs.SerializeToString(), PROTO),
        (b"\x0a\xff", PROTO),
        (request(name=CANARY)[0].SerializeToString(), PROTO),
        (request(value=-5)[0].SerializeToString(), PROTO),
        (b'{"resourceLogs": []}', {"Content-Type": "application/json"}),
        (b'{"resourceMetrics":', {"Content-Type": "application/json"}),
        (b"1", {"Content-Type": "application/json"}),
        (b"not gzip", PROTO | {"Content-Encoding": "gzip"}),
        (
            gzip.compress(b"a") + gzip.compress(b"b"),
            PROTO | {"Content-Encoding": "gzip"},
        ),
    )
    for content, headers in cases:
        response = client.post(
            "/v1/metrics", content=content, headers=METRICS | headers
        )
        assert response.status_code == 400
        assert CANARY not in response.text + caplog.text
    assert client.post("/v1/metrics", content=b"a", headers=METRICS).status_code == 415
    assert summary(client)["total_tokens"] == 0


def test_bounds_reject_whole_batch(sqlite: Engine, client: TestClient, monkeypatch):
    proto_gzip = PROTO | {"Content-Encoding": "gzip"}
    for content, headers in (
        (b"x" * (otlp.MAX_BYTES + 1), PROTO),
        (gzip.compress(b"x" * (otlp.MAX_BYTES + 1)), proto_gzip),
        ((b"x" * 800_000 for _ in range(2)), PROTO),
    ):
        assert (
            client.post(
                "/v1/metrics", content=content, headers=headers | METRICS
            ).status_code
            == 413
        )

    many, point = request()
    attribute(point, "model", CANARY * 30)
    assert (
        client.post(
            "/v1/metrics",
            content=many.SerializeToString(),
            headers=METRICS | PROTO,
        ).status_code
        == 413
    )

    many = request()[0]
    many.resource_metrics.extend(request(session=OTHER)[0].resource_metrics)
    for constant in ("MAX_POINTS", "MAX_SERIES_PER_REQUEST"):
        with monkeypatch.context() as patch:
            patch.setattr(otlp, constant, 1)
            assert (
                client.post(
                    "/v1/metrics",
                    content=many.SerializeToString(),
                    headers=METRICS | PROTO,
                ).status_code
                == 413
            )

    with sqlite.connect() as connection:
        assert (
            connection.scalar(
                select(text("count(*)")).select_from(text("metric_series"))
            )
            == 0
        )


def _post_error(
    client: TestClient, message: ExportMetricsServiceRequest, status: int, code: str
):
    response = client.post(
        "/v1/metrics", content=message.SerializeToString(), headers=METRICS | PROTO
    )
    assert response.status_code == status
    assert Status.FromString(response.content).message == code
    assert response.headers.get("retry-after") == ("61" if status == 429 else None)


def test_database_limits_still_allow_retries(client: TestClient, monkeypatch):
    monkeypatch.setattr(otlp_storage, "MAX_SERIES", 1)
    monkeypatch.setattr(otlp_storage, "MAX_INTERVALS", 2)
    first, _ = request(start=START, end=START + 1, cumulative=False)
    post(client, first)
    _post_error(client, request(session=OTHER)[0], 503, "otlp_storage_full")
    post(client, request(start=START + 1, end=START + 2, cumulative=False)[0])
    _post_error(
        client,
        request(start=START + 2, end=START + 3, cumulative=False)[0],
        503,
        "otlp_storage_full",
    )
    post(client, first)
    assert summary(client)["total_tokens"] == 14


@pytest.mark.parametrize(
    "limit", ["MAX_NEW_SERIES_PER_WINDOW", "MAX_NEW_INTERVALS_PER_WINDOW"]
)
def test_rate_limit_preserves_prefix_and_allows_resume(
    client: TestClient, monkeypatch, limit
):
    monkeypatch.setattr(otlp_storage, limit, 1)
    clock = [180]
    monkeypatch.setattr(otlp_storage, "time", lambda: clock[0])
    first, _ = request(cumulative=False)
    second, _ = request(session=OTHER, cumulative=False)
    batch = ExportMetricsServiceRequest()
    batch.resource_metrics.extend(first.resource_metrics)
    batch.resource_metrics.extend(second.resource_metrics)
    _post_error(client, batch, 429, "otlp_write_rate_exceeded")
    assert summary(client)["total_tokens"] == 7
    post(client, first)
    clock[0] += 60
    _post_error(client, second, 429, "otlp_write_rate_exceeded")
    clock[0] += 1
    post(client, batch)
    assert summary(client)["total_tokens"] == 14
    post(client, batch)


def test_points_cannot_resume_before_retention_floor(
    sqlite: Engine, client: TestClient
):
    second = 10**9
    start = (START // second) * second
    post(client, request(start=start, end=start, value=100)[0])
    post(client, request(start=start, end=start + second, value=105)[0])
    assert summary(client)["total_tokens"] == 5
    retain_before(sqlite, datetime.fromtimestamp(start // second + 2, UTC), apply=True)
    for cumulative in (True, False):
        post(
            client,
            request(
                start=start,
                end=start + 3 * second,
                value=108,
                cumulative=cumulative,
            )[0],
            rejected=1,
        )
    assert summary(client)["total_tokens"] == 0
    post(client, request(start=start + 2 * second, end=start + 4 * second, value=4)[0])
    assert summary(client)["total_tokens"] == 4


@pytest.mark.parametrize("cumulative,age", [(False, 86401), (True, 31 * 86400)])
def test_points_reject_excess_duration_or_age(client, cumulative, age):
    ancient, _ = request(start=START - age * 10**9, end=START, cumulative=cumulative)
    response = client.post(
        "/v1/metrics", content=ancient.SerializeToString(), headers=METRICS | PROTO
    )
    assert response.status_code == 400
    assert summary(client)["total_tokens"] == 0


@pytest.mark.parametrize(
    "name,kind,delta_cap,cumulative_cap",
    [
        ("claude_code.token.usage", "input", 10**9, 10**10),
        ("claude_code.cost.usage", "", 10_000, 100_000),
        ("claude_code.active_time.total", "", 86_400, 30 * 86_400),
        ("claude_code.lines_of_code.count", "added", 100_000, 10_000_000),
    ],
)
@pytest.mark.parametrize("cumulative", [False, True])
def test_point_value_limits(client, name, kind, delta_cap, cumulative_cap, cumulative):
    cap = cumulative_cap if cumulative else delta_cap
    accepted, _ = request(name=name, kind=kind, value=cap, cumulative=cumulative)
    post(client, accepted)
    excessive, _ = request(name=name, kind=kind, value=cap + 1, cumulative=cumulative)
    response = client.post(
        "/v1/metrics", content=excessive.SerializeToString(), headers=METRICS | PROTO
    )
    assert response.status_code == 400


@pytest.mark.parametrize("postgresql", [False, True])
def test_high_volume_token_exports(sqlite: Engine, postgresql: bool):
    claude, _ = request(
        kind="cacheRead",
        start=START - 60 * otlp.NANOSECOND,
        end=START,
        value=8_000_000,
        cumulative=False,
    )
    codex, _ = request(
        name="codex.turn.token_usage",
        kind="total",
        value=75_000_000,
        cumulative=False,
        histogram=True,
    )
    claude.resource_metrics.extend(codex.resource_metrics)
    with (
        postgresql_engine() if postgresql else nullcontext(sqlite) as engine,
        TestClient(
            create_app(
                engine, read_token=READ_CREDENTIAL, metrics_token=METRICS_CREDENTIAL
            )
        ) as client,
    ):
        post(client, claude)
        post(client, claude)
        report = summary(client)
    assert report["otlp_tokens"] == {
        "claude": {"cache_read_tokens": 8_000_000},
        "codex": {"total_tokens": 75_000_000},
    }
    assert report["otlp_token_total"] == 83_000_000


def test_body_limit_under_mount(sqlite: Engine, monkeypatch):
    monkeypatch.setattr(otlp, "MAX_BYTES", 32)
    parent = FastAPI()
    parent.mount("/v1", create_app(sqlite, metrics_token=METRICS_CREDENTIAL))
    with TestClient(parent) as client:
        response = client.post(
            "/v1/v1/metrics",
            content=iter([b"a" * 24, b"b" * 24]),
            headers=METRICS | PROTO,
        )
        outside = client.post("/v1/metrics", content=b"a" * 48, headers=METRICS | PROTO)
    assert response.status_code == 413
    assert response.headers["content-type"] == PROTO["Content-Type"]
    assert Status.FromString(response.content).message == "request_too_large"
    assert outside.status_code == 404
    assert outside.json() == {"detail": "Not Found"}
    with pytest.raises(otlp.MetricLimit):
        otlp._ingest(
            sqlite, b"x" * 33, PROTO["Content-Type"], "identity", otlp.Identity()
        )


@pytest.mark.parametrize("missing", ["google.rpc", "unrelated_python_module"])
def test_otlp_reports_only_missing_optional_modules(
    sqlite: Engine, monkeypatch, missing
):
    original = builtins.__import__

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "cli_consumption" and fromlist and "otlp" in fromlist:
            raise ModuleNotFoundError(name=missing)
        return original(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    expected = (
        MissingOptionalDependencyError
        if missing == "google.rpc"
        else ModuleNotFoundError
    )
    with pytest.raises(expected):
        create_app(sqlite, metrics_token=METRICS_CREDENTIAL)


def test_maximum_metric_batch_allows_concurrent_snapshot(
    sqlite: Engine,
    client: TestClient,
    monkeypatch,
):
    from threading import Event

    with sqlite.connect() as connection:
        busy_timeout = connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
    monkeypatch.setattr(otlp_storage, "MAX_NEW_INTERVALS_PER_WINDOW", otlp.MAX_POINTS)
    message, _ = request(start=START, end=START + 1, cumulative=False)
    metric = message.resource_metrics[0].scope_metrics[0].metrics[0]
    for offset in range(1, otlp.MAX_POINTS):
        point = metric.sum.data_points.add(
            start_time_unix_nano=START + offset,
            time_unix_nano=START + offset + 1,
            as_int=1,
        )
        attribute(point, "type", "input")
        attribute(point, "session.id", SESSION)
    writer_started = Event()

    def detect_lock(_conn, _cursor, statement, _params, _context, _executemany):
        if statement.startswith("UPDATE metric_retention"):
            writer_started.set()

    event.listen(sqlite, "after_cursor_execute", detect_lock)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(post, client, message)
            assert writer_started.wait(5)
            started = time.monotonic()
            response = client.post(
                "/api/v1/snapshots",
                json={"schema_version": 7, "provider": "claude"},
                headers={"Authorization": "Bearer synthetic-ingest"},
            )
            elapsed = time.monotonic() - started
            assert response.status_code == 200, response.text
            assert elapsed < busy_timeout / 1000
            pending.result(timeout=15)
    finally:
        event.remove(sqlite, "after_cursor_execute", detect_lock)


@pytest.mark.parametrize("cumulative", [False, True])
def test_codex_prefers_total_for_each_stream_and_interval(
    client: TestClient,
    cumulative: bool,
):
    def send(kind: str, value: int, step: int) -> None:
        post(
            client,
            request(
                name="codex.turn.token_usage",
                session=None,
                kind=kind,
                cumulative=cumulative,
                histogram=True,
                value=value,
                start=START if cumulative else START + step,
                end=START + step + 1,
            )[0],
        )

    send("total", 7, 0)
    send("input", 3, 0)
    send("output", 4, 0)
    assert summary(client)["total_tokens"] == 7
    send("input", 7 if cumulative else 4, 1)
    send("output", 9 if cumulative else 5, 1)
    assert summary(client)["total_tokens"] == 16
    send("total", 17 if cumulative else 10, 1)
    assert summary(client)["total_tokens"] == 17


def test_opt_in_identities_distinguish_simultaneous_intervals(sqlite: Engine):
    with TestClient(
        create_app(
            sqlite,
            metrics_token=METRICS_CREDENTIAL,
            read_token=READ_CREDENTIAL,
            metrics_identity="raw",
        )
    ) as client:
        for email, count in ((EMAIL, 4), ("another@example.test", 9)):
            message, point = request(session=None, value=count, cumulative=False)
            attribute(point, "user.email", email)
            post(client, message)
            post(client, message)
        assert summary(client)["total_tokens"] == 13
        with sqlite.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT metric_identities.value, metric_intervals.value "
                    "FROM metric_identities JOIN metric_intervals USING (series_id)"
                )
            )
            assert dict(rows.tuples().all()) == {
                "raw:example.otlp@example.test": 4,
                "raw:another@example.test": 9,
            }


@pytest.mark.anyio
async def test_otlp_body_timeout_uses_otlp_error_status(sqlite: Engine, monkeypatch):
    monkeypatch.setattr(otlp, "BODY_TIMEOUT_SECONDS", 0.01)

    async def delayed_body():
        await asyncio.sleep(0.1)
        yield b"body"

    app = create_app(sqlite, metrics_token=METRICS_CREDENTIAL)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/v1/metrics", headers=METRICS | PROTO, content=delayed_body()
        )
    assert response.status_code == 408
    assert response.headers["Content-Type"] == PROTO["Content-Type"]
    assert Status.FromString(response.content).message == "otlp_body_timeout"


CLIENT_SECRETS = {
    "laptop": f"{CANARY}-laptop-{token_urlsafe()}",
    "ci-runner": f"{CANARY}-ci-{token_urlsafe()}",
    "build.01": f"{CANARY}-build-{token_urlsafe()}",
}


def bearer(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def send(client: TestClient, secret: str, message: ExportMetricsServiceRequest) -> Any:
    return client.post(
        "/v1/metrics",
        content=message.SerializeToString(),
        headers=bearer(secret) | PROTO,
    )


def multi_client_app(engine: Engine, labels: tuple[str, ...], **kwargs: Any):
    return create_app(
        engine,
        read_token=READ_CREDENTIAL,
        metrics_clients={label: CLIENT_SECRETS[label] for label in labels},
        **kwargs,
    )


def budget_rows(engine: Engine) -> list[tuple[str, int, int]]:
    with engine.connect() as connection:
        return [
            (row[0], int(row[1]), int(row[2]))
            for row in connection.execute(
                text(
                    "SELECT client, SUM(intervals), SUM(series) "
                    "FROM metric_write_budget GROUP BY client ORDER BY client"
                )
            )
        ]


def database_text(engine: Engine) -> str:
    metadata = MetaData()
    metadata.reflect(engine)
    with engine.connect() as connection:
        return repr(
            [
                connection.execute(select(table)).all()
                for table in metadata.sorted_tables
            ]
        )


@pytest.mark.parametrize(
    "labels", [("laptop", "ci-runner"), ("laptop", "ci-runner", "build.01")]
)
@pytest.mark.parametrize(
    "limit", ["MAX_NEW_SERIES_PER_WINDOW", "MAX_NEW_INTERVALS_PER_WINDOW"]
)
def test_metrics_clients_have_isolated_rolling_budgets(
    sqlite: Engine, monkeypatch, labels: tuple[str, ...], limit: str, caplog
):
    monkeypatch.setattr(otlp_storage, limit, 1)
    clock = [600]
    monkeypatch.setattr(otlp_storage, "time", lambda: clock[0])
    sessions = [str(UUID(int=index + 1)) for index in range(2 * len(labels))]
    with TestClient(multi_client_app(sqlite, labels)) as client:
        exhausted, *others = labels
        assert (
            send(
                client,
                CLIENT_SECRETS[exhausted],
                request(session=sessions[0], cumulative=False)[0],
            ).status_code
            == 200
        )
        refused = send(
            client,
            CLIENT_SECRETS[exhausted],
            request(session=sessions[1], cumulative=False)[0],
        )
        assert refused.status_code == 429
        assert refused.headers["retry-after"] == "61"
        assert Status.FromString(refused.content).message == (
            "otlp_write_rate_exceeded"
        )
        # A saturated client leaves every other client's budget intact.
        for index, label in enumerate(others, start=1):
            post_ok = send(
                client,
                CLIENT_SECRETS[label],
                request(session=sessions[2 * index], cumulative=False)[0],
            )
            assert post_ok.status_code == 200, post_ok.text
            assert (
                send(
                    client,
                    CLIENT_SECRETS[label],
                    request(session=sessions[2 * index + 1], cumulative=False)[0],
                ).status_code
                == 429
            )
        assert summary(client)["total_tokens"] == 7 * len(labels)
        assert [row[0] for row in budget_rows(sqlite)] == sorted(labels)
        clock[0] += 61
        assert (
            send(
                client,
                CLIENT_SECRETS[exhausted],
                request(session=sessions[1], cumulative=False)[0],
            ).status_code
            == 200
        )
        bodies = refused.text + caplog.text
    assert all(secret not in bodies for secret in CLIENT_SECRETS.values())
    assert CANARY not in database_text(sqlite)


def test_global_storage_cap_applies_to_every_client(sqlite: Engine, monkeypatch):
    monkeypatch.setattr(otlp_storage, "MAX_INTERVALS", 2)
    labels = ("laptop", "ci-runner", "build.01")
    with TestClient(multi_client_app(sqlite, labels)) as client:
        for label, session in zip(labels[:2], (SESSION, OTHER), strict=True):
            assert (
                send(
                    client, CLIENT_SECRETS[label], request(session=session)[0]
                ).status_code
                == 200
            )
        # The third client still has its own budget but no global capacity.
        for label in labels:
            response = send(
                client,
                CLIENT_SECRETS[label],
                request(session=str(UUID(int=99)))[0],
            )
            assert response.status_code == 503
            assert "retry-after" not in response.headers
            assert Status.FromString(response.content).message == "otlp_storage_full"
        # Existing observations remain retryable by any client.
        for label in labels:
            assert (
                send(
                    client, CLIENT_SECRETS[label], request(session=SESSION)[0]
                ).status_code
                == 200
            )
        assert summary(client)["total_tokens"] == 14


@pytest.mark.parametrize("postgresql", [False, True])
def test_replays_from_several_clients_are_idempotent_and_free(
    sqlite: Engine, postgresql: bool, monkeypatch
):
    monkeypatch.setattr(otlp_storage, "MAX_NEW_INTERVALS_PER_WINDOW", 2)
    labels = ("laptop", "ci-runner", "build.01")
    delta, _ = request(cumulative=False, value=5)
    cumulative, _ = request(session=OTHER, value=9)
    batch = ExportMetricsServiceRequest()
    batch.resource_metrics.extend(delta.resource_metrics)
    batch.resource_metrics.extend(cumulative.resource_metrics)
    with (
        postgresql_engine() if postgresql else nullcontext(sqlite) as engine,
        TestClient(multi_client_app(engine, labels)) as client,
    ):
        assert send(client, CLIENT_SECRETS["laptop"], batch).status_code == 200
        with ThreadPoolExecutor(max_workers=3) as executor:
            statuses = list(
                executor.map(
                    lambda label: (
                        send(client, CLIENT_SECRETS[label], batch).status_code
                    ),
                    labels * 3,
                )
            )
        assert statuses == [200] * 9
        assert summary(client)["total_tokens"] == 14
        # Only the first writer paid for the new rows; replays are free.
        assert budget_rows(engine) == [("laptop", 2, 2)]
        # The first client is now saturated, but its replays still succeed.
        assert send(client, CLIENT_SECRETS["laptop"], batch).status_code == 200
        conflict, _ = request(cumulative=False, value=6)
        assert send(client, CLIENT_SECRETS["ci-runner"], conflict).status_code == 200
        assert summary(client)["total_tokens"] == 14


def test_revoked_metrics_client_is_refused_and_others_continue(sqlite: Engine):
    labels = ("laptop", "ci-runner")
    with TestClient(multi_client_app(sqlite, labels)) as client:
        for label in labels:
            assert (
                send(
                    client, CLIENT_SECRETS[label], request(session=SESSION)[0]
                ).status_code
                == 200
            )
    # Revocation removes one label from the configuration and restarts.
    with TestClient(multi_client_app(sqlite, ("laptop",))) as client:
        revoked = send(client, CLIENT_SECRETS["ci-runner"], request()[0])
        assert revoked.status_code == 401
        assert Status.FromString(revoked.content).message == ("authentication_required")
        assert (
            send(
                client,
                CLIENT_SECRETS["laptop"],
                request(start=START + 1, end=START + 2, value=9)[0],
            ).status_code
            == 200
        )
        # The replayed first interval is counted once, plus the new run.
        assert summary(client)["total_tokens"] == 16


def test_single_metrics_token_is_the_default_client(sqlite: Engine, client: TestClient):
    post(client, request()[0])
    assert budget_rows(sqlite) == [("default", 1, 1)]
    with TestClient(
        create_app(
            sqlite,
            read_token=READ_CREDENTIAL,
            metrics_token=METRICS_CREDENTIAL,
            metrics_clients={"laptop": CLIENT_SECRETS["laptop"]},
        )
    ) as combined:
        post(combined, request(session=OTHER)[0])
        assert (
            send(
                combined, CLIENT_SECRETS["laptop"], request(start=START + 1)[0]
            ).status_code
            == 200
        )
    assert budget_rows(sqlite) == [("default", 2, 2), ("laptop", 1, 0)]


def test_unknown_or_other_scope_tokens_cannot_write_metrics(sqlite: Engine, caplog):
    ingest = f"{CANARY}-ingest-{token_urlsafe()}"
    with TestClient(
        create_app(
            sqlite,
            ingest,
            read_token=READ_CREDENTIAL,
            metrics_clients={"laptop": CLIENT_SECRETS["laptop"]},
        )
    ) as client:
        message = request()[0]
        prefix = CLIENT_SECRETS["laptop"][:-1]
        for headers, code in (
            (bearer(CLIENT_SECRETS["ci-runner"]), 401),
            (bearer(prefix), 401),
            (bearer(CLIENT_SECRETS["laptop"] + "x"), 401),
            ({"Authorization": CLIENT_SECRETS["laptop"]}, 401),
            (bearer(ingest), 403),
            (READ, 403),
        ):
            response = client.post(
                "/v1/metrics",
                content=message.SerializeToString(),
                headers=PROTO | headers,
            )
            assert response.status_code == code
            assert CANARY not in response.text
            assert all(CANARY not in value for value in response.headers.values())
        laptop = bearer(CLIENT_SECRETS["laptop"])
        assert client.get("/api/v1/reporting/otlp", headers=laptop).status_code == 403
        assert (
            client.post("/api/v1/snapshots", json={}, headers=laptop).status_code == 403
        )
        assert summary(client)["total_tokens"] == 0
    assert CANARY not in caplog.text
    assert CANARY not in database_text(sqlite)


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"metrics_clients": {"Laptop": "a" * 32}}, "invalid metrics client label"),
        ({"metrics_clients": {"": "a" * 32}}, "invalid metrics client label"),
        ({"metrics_clients": {"x" * 33: "a" * 32}}, "invalid metrics client label"),
        ({"metrics_clients": {"-lead": "a" * 32}}, "invalid metrics client label"),
        ({"metrics_clients": {CANARY: "a" * 32}}, "invalid metrics client label"),
        (
            {"metrics_token": "a" * 32, "metrics_clients": {"default": "b" * 32}},
            "reserved",
        ),
        ({"metrics_clients": {"default": "b" * 32}}, "reserved"),
        (
            {"metrics_clients": {"laptop": "a" * 32, "ci": "a" * 32}},
            "a metrics client reuses another credential",
        ),
        (
            {"read_token": "a" * 32, "metrics_clients": {"laptop": "a" * 32}},
            "a metrics client reuses another credential",
        ),
        (
            {"metrics_token": "a" * 32, "metrics_clients": {"laptop": "a" * 32}},
            "a metrics client reuses another credential",
        ),
        ({"metrics_clients": {"laptop": ""}}, "invalid API credential"),
        ({"metrics_clients": {"laptop": "with space"}}, "invalid API credential"),
        (
            {"metrics_clients": {f"c{index}": f"s{index:02}" for index in range(33)}},
            "at most 32",
        ),
    ],
)
def test_metrics_client_configuration_is_validated_without_secrets(
    sqlite: Engine, kwargs: dict[str, Any], message: str
):
    with pytest.raises(ValueError, match=message) as raised:
        create_app(sqlite, **kwargs)
    rendered = str(raised.value)
    assert "a" * 32 not in rendered
    assert "b" * 32 not in rendered
    assert CANARY not in rendered
    assert "with space" not in rendered


def test_api_credential_shared_with_metrics_client_is_rejected(sqlite: Engine):
    with pytest.raises(ValueError, match="a metrics client reuses another credential"):
        create_app(
            sqlite,
            CLIENT_SECRETS["laptop"],
            metrics_clients={"laptop": CLIENT_SECRETS["laptop"]},
        )
    with pytest.raises(ValueError, match="dedicated metrics token"):
        create_app(sqlite, metrics_clients={}, metrics_identity="hmac")


@pytest.mark.parametrize("postgresql", [False, True])
def test_client_budget_migration_round_trip(sqlite: Engine, postgresql: bool):
    with postgresql_engine() if postgresql else nullcontext(sqlite) as engine:
        upgrade_database(engine)
        downgrade_database(engine, "0015")
        columns = {
            column["name"]
            for column in inspect(engine).get_columns("metric_write_budget")
        }
        assert columns == {"second", "intervals", "series"}
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO metric_write_budget (second, intervals, series) "
                    "VALUES (100, 3, 1), (101, 4, 2)"
                )
            )
        upgrade_database(engine)
        assert budget_rows(engine) == [("default", 7, 3)]
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO metric_write_budget "
                    "(client, second, intervals, series) "
                    "VALUES ('laptop', 100, 5, 2), ('laptop', 102, 1, 0)"
                )
            )
        downgrade_database(engine, "0015")
        with engine.connect() as connection:
            assert [
                tuple(int(value) for value in row)
                for row in connection.execute(
                    text(
                        "SELECT second, intervals, series "
                        "FROM metric_write_budget ORDER BY second"
                    )
                )
            ] == [(100, 8, 3), (101, 4, 2), (102, 1, 0)]
        upgrade_database(engine)
        with engine.connect() as connection:
            assert (
                connection.scalar(text("SELECT version_num FROM alembic_version"))
                == "0018"
            )
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO metric_write_budget "
                    "(client, second, intervals, series) VALUES ('', 1, 1, 1)"
                )
            )


def test_shared_series_cap_wins_over_client_interval_budget(
    sqlite: Engine, monkeypatch
):
    monkeypatch.setattr(otlp_storage, "MAX_SERIES", 1)
    monkeypatch.setattr(otlp_storage, "MAX_NEW_INTERVALS_PER_WINDOW", 1)
    with TestClient(multi_client_app(sqlite, ("laptop", "ci-runner"))) as client:
        assert send(client, CLIENT_SECRETS["laptop"], request()[0]).status_code == 200
        # Both clients see the same storage error for a new series.
        for label in ("laptop", "ci-runner"):
            response = send(client, CLIENT_SECRETS[label], request(session=OTHER)[0])
            assert response.status_code == 503
            assert "retry-after" not in response.headers
            assert Status.FromString(response.content).message == "otlp_storage_full"


def test_named_metrics_client_requires_a_distinct_token(sqlite: Engine):
    with pytest.raises(ValueError, match="invalid API credential") as raised:
        create_app(sqlite, metrics_clients=cast(Any, {"build": None}))
    assert "build" not in str(raised.value)
    # A label equal to a configured token would store that token in SQL.
    label_shaped = "synthetic-token-shaped-as-label"
    with pytest.raises(ValueError, match="invalid API credential") as raised:
        create_app(
            sqlite, metrics_clients={"laptop": label_shaped, label_shaped: "x" * 32}
        )
    assert label_shaped not in str(raised.value)
    # The collision is refused before any message quotes the label.
    for clients in ({label_shaped: ""}, {label_shaped: cast(Any, None)}):
        with pytest.raises(ValueError, match="invalid API credential") as raised:
            create_app(
                sqlite,
                read_token=label_shaped,
                metrics_token="z" * 32,
                metrics_clients=clients,
            )
        assert label_shaped not in str(raised.value)
    # Neither a reserved label nor a malformed token quotes a configured value.
    reserved = "default"
    with pytest.raises(ValueError, match="reserved") as raised:
        create_app(
            sqlite,
            read_token=reserved,
            metrics_token="z" * 32,
            metrics_clients={reserved: "y" * 32},
        )
    assert "'default'" not in str(raised.value)
    with pytest.raises(ValueError, match="invalid API credential"):
        create_app(sqlite, read_token=cast(Any, ["unhashable"]))


@pytest.mark.anyio
async def test_one_client_cannot_hold_every_request_slot(sqlite: Engine):
    release = asyncio.Event()
    started = asyncio.Event()
    waiting = 0

    async def held_body():
        nonlocal waiting
        waiting += 1
        if waiting == otlp.MAX_CONCURRENT_PER_CLIENT:
            started.set()
        await release.wait()
        yield request()[0].SerializeToString()

    app = multi_client_app(sqlite, ("laptop", "ci-runner"))
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        laptop = bearer(CLIENT_SECRETS["laptop"]) | PROTO
        held = [
            asyncio.create_task(
                client.post("/v1/metrics", headers=laptop, content=held_body())
            )
            for _ in range(otlp.MAX_CONCURRENT_PER_CLIENT)
        ]
        await asyncio.wait_for(started.wait(), 5)
        busy = await client.post(
            "/v1/metrics", headers=laptop, content=request()[0].SerializeToString()
        )
        other = await client.post(
            "/v1/metrics",
            headers=bearer(CLIENT_SECRETS["ci-runner"]) | PROTO,
            content=request(session=OTHER)[0].SerializeToString(),
        )
        release.set()
        responses = await asyncio.gather(*held)
    assert busy.status_code == 429
    assert busy.headers["retry-after"] == "10"
    assert Status.FromString(busy.content).message == "otlp_busy"
    assert other.status_code == 200
    assert [response.status_code for response in responses] == [200, 200]


@pytest.mark.anyio
async def test_single_metrics_token_keeps_shared_slots(sqlite: Engine):
    release = asyncio.Event()
    started = asyncio.Event()
    waiting = 0

    async def held_body():
        nonlocal waiting
        waiting += 1
        if waiting == otlp.MAX_CONCURRENT:
            started.set()
        await release.wait()
        yield request()[0].SerializeToString()

    app = create_app(sqlite, metrics_token=METRICS_CREDENTIAL)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        held = [
            asyncio.create_task(
                client.post("/v1/metrics", headers=METRICS | PROTO, content=held_body())
            )
            for _ in range(otlp.MAX_CONCURRENT)
        ]
        await asyncio.wait_for(started.wait(), 5)
        busy = await client.post(
            "/v1/metrics",
            headers=METRICS | PROTO,
            content=request()[0].SerializeToString(),
        )
        release.set()
        responses = await asyncio.gather(*held)
    assert busy.status_code == 503
    assert "retry-after" not in busy.headers
    assert Status.FromString(busy.content).message == "otlp_busy"
    assert {response.status_code for response in responses} == {200}
