"""Bounded OTLP/HTTP decoding. Imported only when the endpoint is configured."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import time
import zlib
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from google.protobuf.json_format import Parse, ParseError
from google.protobuf.message import DecodeError
from google.rpc.status_pb2 import Status
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
    ExportMetricsServiceResponse,
)
from sqlalchemy.engine import Engine
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.types import Scope

from cli_consumption.adapters.otlp import (
    DISCARDED_ATTRIBUTES,
    METRICS,
    SERIES_ATTRIBUTES,
    SESSION_ATTRIBUTE,
    TOKEN_KINDS,
    Instrument,
)
from cli_consumption.dashboard import _dashboard_snapshot
from cli_consumption.otlp_storage import (
    DEFAULT_CLIENT,
    MetricPoint,
    MetricWriteLimit,
    metric_summary,
    session_fingerprint,
    store_points,
)
from cli_consumption.reporting_api import (
    CACHE_HEADERS,
    REPORTING_TIMEOUT_SECONDS,
    ReportingRuntime,
)

MAX_BYTES = 1024 * 1024
MAX_POINTS = 2_048
MAX_SERIES_PER_REQUEST = 512
MAX_ATTRIBUTES = 32
MAX_ATTRIBUTE_BYTES = 256
MAX_CONCURRENT = 4
# With several clients, one token cannot occupy every shared request slot.
MAX_CONCURRENT_PER_CLIENT = 2
BODY_TIMEOUT_SECONDS = 10.0
NANOSECOND = 10**9
MAX_DELTA_DURATION_NS = 86400 * NANOSECOND
MAX_POINT_AGE_NS = 30 * MAX_DELTA_DURATION_NS
MAX_CLOCK_SKEW_NS = 300 * NANOSECOND
# Token and cost ceilings bound stored values and sums in their persisted units.
VALUE_LIMITS = {
    **dict.fromkeys(TOKEN_KINDS, (10**9, 10**10)),
    "cost_microusd": (10**10, 10**11),
    "active_time_ms": (86_400_000, 2_592_000_000),
    "lines_added": (100_000, 10_000_000),
    "lines_removed": (100_000, 10_000_000),
}
EVENT_LIMITS = (1_000, 100_000)
IDENTITY_FIELDS = ("user.email", "user.account_uuid", "organization.id")
_SERIES_LABEL = re.compile(r"[A-Za-z0-9._:/@+ -]{1,128}")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")
_CONTENT_TYPES = {"application/x-protobuf", "application/json"}


class InvalidMetrics(ValueError):
    pass


class MetricLimit(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Identity:
    mode: str = "off"
    key: bytes = b""

    def __post_init__(self) -> None:
        if self.mode not in {"off", "hmac", "raw"}:
            raise ValueError("invalid OTLP identity mode")
        if self.mode == "hmac" and len(self.key) < 32:
            raise ValueError("OTLP identity HMAC requires a key of at least 32 bytes")

    def normalize(self, attributes: dict[str, str]) -> tuple[tuple[str, str], ...]:
        if self.mode == "off":
            return ()
        result = []
        for field in IDENTITY_FIELDS:
            value = attributes.get(field)
            if value is None:
                continue
            if field == "user.email":
                if (
                    not value.isascii()
                    or not value.isprintable()
                    or (len(value) > 254 or not _EMAIL.fullmatch(value))
                ):
                    raise InvalidMetrics
                value = value.lower()
            else:
                value = _uuid(value)
            if self.mode == "raw":
                result.append((field, f"raw:{value}"))
            else:
                digest = hmac.new(
                    self.key, f"otlp-identity\0{field}\0{value}".encode(), "sha256"
                ).hexdigest()
                result.append((field, f"hmac-sha256:{digest}"))
        return tuple(result)


def _uuid(value: str) -> str:
    try:
        normalized = str(UUID(value))
    except ValueError:
        raise InvalidMetrics from None
    if value.lower() != normalized:
        raise InvalidMetrics
    return normalized


def _attributes(items: Any, identity: Identity) -> dict[str, str]:
    if len(items) > MAX_ATTRIBUTES:
        raise MetricLimit
    result: dict[str, str] = {}
    seen: set[str] = set()
    for item in items:
        key = item.key
        if key in IDENTITY_FIELDS and identity.mode == "off":
            continue
        if key in seen:
            raise InvalidMetrics
        seen.add(key)
        if key in DISCARDED_ATTRIBUTES and key not in {
            "type",
            "token_type",
            "decision",
        }:
            # Standard metadata has no effect on the series, but is still bounded.
            if item.value.ByteSize() > MAX_ATTRIBUTE_BYTES + 3:
                raise MetricLimit
            continue
        if (
            key not in SERIES_ATTRIBUTES
            and key not in IDENTITY_FIELDS
            and key not in SESSION_ATTRIBUTE.values()
            and key not in {"type", "token_type", "decision"}
        ):
            raise InvalidMetrics
        if item.value.WhichOneof("value") != "string_value":
            raise InvalidMetrics
        value = item.value.string_value
        if len(value.encode()) > MAX_ATTRIBUTE_BYTES:
            raise MetricLimit
        result[key] = value
    return result


def _merge(*attributes: dict[str, str]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for group in attributes:
        for key, value in group.items():
            if key in merged and merged[key] != value:
                raise InvalidMetrics
            merged[key] = value
    return merged


def _point(
    point: Any,
    instrument: Instrument,
    metric_name: str,
    cumulative: bool,
    attributes: dict[str, str],
    identity: Identity,
    now_ns: int,
) -> MetricPoint:
    start, end = point.start_time_unix_nano, point.time_unix_nano
    if (
        point.flags
        or not max(1, now_ns - MAX_POINT_AGE_NS)
        <= start
        <= end
        <= now_ns + MAX_CLOCK_SKEW_NS
        or (not cumulative and not 0 < end - start <= MAX_DELTA_DURATION_NS)
    ):
        raise InvalidMetrics
    session = attributes.get(SESSION_ATTRIBUTE[instrument.provider])
    if session is not None:
        session = _uuid(session)
    discriminator_keys = attributes.keys() & {"type", "token_type", "decision"}
    if metric_name == "claude_code.active_time.total":
        discriminator_keys -= {"type"}
    if discriminator_keys - {instrument.attribute}:
        raise InvalidMetrics
    kind = instrument.normalize_kind(attributes.get(instrument.attribute))
    if kind is None:
        raise InvalidMetrics
    if instrument.histogram:
        if not point.HasField("sum"):
            raise InvalidMetrics
        number = point.sum
    else:
        field = point.WhichOneof("value")
        if field is None:
            raise InvalidMetrics
        number = getattr(point, field)
    value = Decimal(str(number)) * instrument.scale
    limit = VALUE_LIMITS.get(kind, EVENT_LIMITS)[int(cumulative)]
    if not value.is_finite() or not 0 <= value <= limit:
        raise InvalidMetrics
    if instrument.scale == 1 and value != int(value):
        raise InvalidMetrics

    dimensions = []
    for key in sorted(attributes.keys() & SERIES_ATTRIBUTES):
        raw = attributes[key]
        if key in {"service.instance.id", "turn.id"}:
            raw = _uuid(raw)
        elif not _SERIES_LABEL.fullmatch(raw):
            raise InvalidMetrics
        dimensions.append((key, raw))
    if instrument.attribute != "type" and "type" in attributes:
        if metric_name != "claude_code.active_time.total" or attributes["type"] not in {
            "cli",
            "user",
        }:
            raise InvalidMetrics
        dimensions.append(("type", attributes["type"]))
    session_key = session_fingerprint(instrument.provider, session) if session else None
    identities = identity.normalize(attributes)
    stream_key = hashlib.sha256(
        json.dumps(
            ["otlp-stream-v1", metric_name, session_key, dimensions, identities]
        ).encode()
    ).hexdigest()
    series = hashlib.sha256(f"{stream_key}\0{kind}".encode()).hexdigest()
    return MetricPoint(
        series,
        stream_key,
        instrument.provider,
        kind,
        session_key,
        identities,
        point.start_time_unix_nano,
        point.time_unix_nano,
        cumulative,
        session is not None or "service.instance.id" in attributes,
        round(value),
    )


def _bounded_batches(
    message: ExportMetricsServiceRequest,
) -> Iterator[tuple[Any, Any, Any, str | None, Any, Any]]:
    if len(message.resource_metrics) > MAX_POINTS:
        raise MetricLimit
    structure_count = point_count = 0
    for resource in message.resource_metrics:
        for scope in resource.scope_metrics:
            structure_count += 1
            if structure_count > MAX_POINTS:
                raise MetricLimit
            for metric in scope.metrics:
                structure_count += 1
                shape = metric.WhichOneof("data")
                data = getattr(metric, shape) if shape else None
                batch = data.data_points if data is not None else ()
                point_count += len(batch)
                if point_count > MAX_POINTS or structure_count > MAX_POINTS:
                    raise MetricLimit
                yield resource.resource, scope.scope, metric, shape, data, batch


def _decode(
    body: bytes, content_type: str, identity: Identity
) -> tuple[list[MetricPoint], int]:
    message = ExportMetricsServiceRequest()
    try:
        if content_type == "application/json":
            Parse(body.decode("utf-8"), message, max_recursion_depth=20)
        else:
            message.ParseFromString(body)
    except (
        DecodeError,
        ParseError,
        UnicodeError,
        RecursionError,
        ValueError,
        OverflowError,
        TypeError,
    ):
        raise InvalidMetrics from None
    batches = list(_bounded_batches(message))
    if content_type != "application/json":
        stripped = ExportMetricsServiceRequest()
        stripped.CopyFrom(message)
        stripped.DiscardUnknownFields()
        if stripped != message:
            raise InvalidMetrics
    points: list[MetricPoint] = []
    seen_series: set[str] = set()
    rejected = 0
    now_ns = time.time_ns()
    for resource, scope, metric, shape, data, batch in batches:
        instrument = METRICS.get(metric.name)
        expected = "histogram" if instrument and instrument.histogram else "sum"
        if (
            instrument is None
            or data is None
            or shape != expected
            or not batch
            or data.aggregation_temporality not in {1, 2}
            or (shape == "sum" and not data.is_monotonic)
            or metric.unit not in {"", instrument.unit or "1"}
        ):
            rejected += len(batch) or 1
            continue
        try:
            common = _merge(
                _attributes(resource.attributes, identity),
                _attributes(scope.attributes, identity),
            )
        except InvalidMetrics:
            rejected += len(batch)
            continue
        for item in batch:
            try:
                point = _point(
                    item,
                    instrument,
                    metric.name,
                    data.aggregation_temporality == 2,
                    _merge(common, _attributes(item.attributes, identity)),
                    identity,
                    now_ns,
                )
            except InvalidMetrics:
                rejected += 1
                continue
            seen_series.add(point.series_id)
            if len(seen_series) > MAX_SERIES_PER_REQUEST:
                raise MetricLimit
            points.append(point)
    if not points:
        raise InvalidMetrics
    return points, rejected


def _ingest(
    engine: Engine,
    body: bytes,
    content_type: str,
    encoding: str,
    identity: Identity,
    client: str = DEFAULT_CLIENT,
) -> int:
    if len(body) > MAX_BYTES:
        raise MetricLimit
    if encoding == "gzip":
        try:
            decoder = zlib.decompressobj(wbits=31)
            body = decoder.decompress(body, MAX_BYTES + 1)
        except zlib.error:
            raise InvalidMetrics from None
        if len(body) > MAX_BYTES:
            raise MetricLimit
        if not decoder.eof or decoder.unused_data:
            raise InvalidMetrics
    points, rejected = _decode(body, content_type, identity)
    return rejected + (store_points(engine, points, client) if points else 0)


async def _read_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BYTES:
            raise MetricLimit
        body.extend(chunk)
    return bytes(body)


def _content_type(headers: Headers) -> str:
    return headers.get("content-type", "").split(";", 1)[0].strip().lower()


def error_response(
    scope: Scope,
    status_code: int,
    code: str,
    headers: dict[str, str] | None = None,
) -> Response:
    media_type = _content_type(Headers(scope=scope))
    content: bytes | str
    if media_type == "application/x-protobuf":
        content = Status(message=code).SerializeToString()
    else:
        content = json.dumps({"message": code})
        media_type = "application/json"
    return Response(
        content,
        status_code,
        headers={**CACHE_HEADERS, **(headers or {})},
        media_type=media_type,
    )


def install_otlp_routes(
    app: FastAPI,
    engine: Engine,
    require_scopes: Any,
    identity: Identity,
    reporting: ReportingRuntime,
    client_count: int = 1,
) -> None:
    slots = asyncio.Semaphore(MAX_CONCURRENT)
    # Keys are authenticated labels, bounded by the configured clients. A
    # single client keeps the shared slots and their 503 response.
    client_slots: dict[str, asyncio.Semaphore] = {}

    # A default-value dependency survives postponed annotation evaluation.
    authorize_metrics = Depends(require_scopes("metrics"))

    @app.post("/v1/metrics")
    async def receive_metrics(
        request: Request,
        client: str | None = authorize_metrics,
    ) -> Response:
        content_type = _content_type(request.headers)
        encoding = request.headers.get("content-encoding", "identity").lower()
        if content_type not in _CONTENT_TYPES or encoding not in {"gzip", "identity"}:
            raise HTTPException(415, "unsupported_otlp_encoding", headers=CACHE_HEADERS)
        label = client or DEFAULT_CLIENT
        own_slots = (
            client_slots.setdefault(label, asyncio.Semaphore(MAX_CONCURRENT_PER_CLIENT))
            if client_count > 1
            else nullcontext()
        )
        if isinstance(own_slots, asyncio.Semaphore) and own_slots.locked():
            raise HTTPException(
                429,
                "otlp_busy",
                headers={
                    **CACHE_HEADERS,
                    "Retry-After": str(int(BODY_TIMEOUT_SECONDS)),
                },
            )
        if slots.locked():
            raise HTTPException(503, "otlp_busy", headers=CACHE_HEADERS)
        async with own_slots, slots:
            try:
                body = await asyncio.wait_for(_read_body(request), BODY_TIMEOUT_SECONDS)
                rejected = await run_in_threadpool(
                    _ingest,
                    engine,
                    body,
                    content_type,
                    encoding,
                    identity,
                    label,
                )
            except TimeoutError:
                raise HTTPException(408, "otlp_body_timeout") from None
            except MetricWriteLimit as error:
                raise HTTPException(
                    429 if error.code == "otlp_write_rate_exceeded" else 503,
                    error.code,
                    headers=(
                        {"Retry-After": str(error.retry_after)}
                        if error.retry_after is not None
                        else None
                    ),
                ) from None
            except MetricLimit:
                raise HTTPException(
                    413, "otlp_limit_exceeded", headers=CACHE_HEADERS
                ) from None
            except InvalidMetrics:
                raise HTTPException(
                    400, "invalid_otlp_metrics", headers=CACHE_HEADERS
                ) from None
        if content_type == "application/json":
            if rejected:
                return Response(
                    json.dumps(
                        {
                            "partialSuccess": {
                                "rejectedDataPoints": str(rejected),
                                "errorMessage": "unsupported or invalid metric points",
                            }
                        }
                    ),
                    media_type=content_type,
                    headers=CACHE_HEADERS,
                )
            return Response("{}", media_type=content_type, headers=CACHE_HEADERS)
        response = ExportMetricsServiceResponse()
        if rejected:
            response.partial_success.rejected_data_points = rejected
            response.partial_success.error_message = (
                "unsupported or invalid metric points"
            )
        return Response(
            response.SerializeToString(),
            media_type=content_type,
            headers=CACHE_HEADERS,
        )

    @app.get("/api/v1/reporting/otlp", dependencies=[Depends(require_scopes("read"))])
    def read_metrics() -> Response:
        with (
            reporting.report_slot(),
            _dashboard_snapshot(
                engine, timeout_seconds=REPORTING_TIMEOUT_SECONDS
            ) as connection,
        ):
            summary = metric_summary(connection)
        return Response(
            json.dumps(summary), media_type="application/json", headers=CACHE_HEADERS
        )
