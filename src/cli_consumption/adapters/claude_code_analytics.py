"""Bounded reader for the Anthropic Console Claude Code Analytics Admin API."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, DecimalException
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from cli_consumption.pricing import bundled_pricing

ENDPOINT = "https://api.anthropic.com/v1/organizations/usage_report/claude_code"
API_VERSION = "2026-10-21"
PAGE_SIZE = 100
MAX_PAGES = 100
MAX_PAGE_BYTES = 1024 * 1024
MAX_REPORT_BYTES = 16 * MAX_PAGE_BYTES
MAX_MODELS = 64
REQUEST_TIMEOUT = 10
REPORT_TIMEOUT = 90

Count = Annotated[int, Field(ge=0, le=10**12)]
Label = Annotated[str, Field(min_length=1, max_length=254)]
Tool = Literal["edit_tool", "multi_edit_tool", "write_tool", "notebook_edit_tool"]
IdentityMode = Literal["off", "hmac", "raw"]
_EMAIL = re.compile(
    r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\."
    r"(?:[a-z]{2,}|xn--[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)",
    re.IGNORECASE | re.ASCII,
)
_ADMIN_KEY = re.compile(r"sk-ant-admin[0-9]{2}-[A-Za-z0-9_-]{8,480}")


class AnalyticsImportError(RuntimeError):
    """Fixed diagnostic for a failed import."""


class _WireModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _UserActor(_WireModel):
    type: Literal["user_actor"]
    email_address: Label


class _ApiActor(_WireModel):
    type: Literal["api_actor"]
    api_key_name: Label


class _Lines(_WireModel):
    added: Count
    removed: Count


class _Core(_WireModel):
    num_sessions: Count
    lines_of_code: _Lines
    commits_by_claude_code: Count
    pull_requests_by_claude_code: Count


class _ToolActions(_WireModel):
    accepted: Count
    rejected: Count


class _Tokens(_WireModel):
    input: Count
    output: Count
    cache_read: Count
    cache_creation: Count


class _EstimatedCost(_WireModel):
    currency: Literal["USD"]
    amount: Decimal

    @field_validator("amount", mode="before")
    @classmethod
    def bounded_amount(cls, amount: object) -> Decimal:
        if type(amount) is int:
            amount = Decimal(amount)
        if not isinstance(amount, Decimal) or not 0 <= amount <= 10**7:
            raise ValueError
        # A ten-thousandth of a cent is the smallest supported unit.
        bounded = amount.quantize(Decimal("0.0001"))
        if bounded != amount:
            raise ValueError
        return bounded


class _ModelUsage(_WireModel):
    model: Annotated[str, Field(max_length=96, pattern=r"^claude-[a-z0-9][a-z0-9.-]*$")]
    tokens: _Tokens
    estimated_cost: _EstimatedCost


class _Record(_WireModel):
    date: Annotated[
        str,
        Field(pattern=r"^\d{4}-\d{2}-\d{2}T00:00:00(\.0+)?(Z|\+00:00)$", max_length=32),
    ]
    actor: Annotated[_UserActor | _ApiActor, Field(discriminator="type")]
    organization_id: Annotated[
        str, Field(pattern=r"^[a-fA-F0-9]{8}(-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}$")
    ]
    customer_type: Literal["api", "subscription"]
    terminal_type: Label
    subscription_type: Literal["enterprise", "team"] | None = None
    is_remote: bool
    core_metrics: _Core
    tool_actions: dict[Tool, _ToolActions]
    model_breakdown: Annotated[list[_ModelUsage], Field(max_length=MAX_MODELS)]


class _Page(_WireModel):
    data: Annotated[list[_Record], Field(max_length=PAGE_SIZE)]
    has_more: bool
    next_page: Annotated[str, Field(pattern=r"^[!-~]{1,2048}$")] | None


@dataclass(slots=True)
class _Totals:
    core: Counter[str] = field(default_factory=Counter)
    tools: dict[str, Counter[str]] = field(default_factory=dict)
    models: dict[str, Counter[str]] = field(default_factory=dict)

    def add(self, record: _Record) -> None:
        core = record.core_metrics
        self.core.update(
            sessions=core.num_sessions,
            lines_added=core.lines_of_code.added,
            lines_removed=core.lines_of_code.removed,
            commits=core.commits_by_claude_code,
            pull_requests=core.pull_requests_by_claude_code,
        )
        for name, actions in record.tool_actions.items():
            self.tools.setdefault(name, Counter()).update(
                accepted=actions.accepted, rejected=actions.rejected
            )
        for usage in record.model_breakdown:
            # Only bundled identifiers may leave the importer. Pricing rates
            # play no part in the vendor-reported cost.
            model = bundled_pricing().index.get(usage.model, "other")
            self.models.setdefault(model, Counter()).update(
                input_tokens=usage.tokens.input,
                output_tokens=usage.tokens.output,
                cache_read_tokens=usage.tokens.cache_read,
                cache_creation_tokens=usage.tokens.cache_creation,
                # One USD cent is 10,000 microdollars.
                estimated_cost_microusd=int(usage.estimated_cost.amount * 10_000),
            )

    def as_dict(self) -> dict[str, object]:
        return {"core": self.core, "tools": self.tools, "models": self.models}


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _invalid_constant(_: str) -> None:
    raise ValueError


def _parse_page(body: bytearray) -> _Page:
    try:
        return _Page.model_validate(
            json.loads(
                body.decode("utf-8"),
                object_pairs_hook=_unique_keys,
                parse_float=Decimal,
                parse_constant=_invalid_constant,
            )
        )
    except (ValueError, RecursionError, DecimalException):
        pass
    # Keep the original payload and validation details out of diagnostics.
    raise AnalyticsImportError("analytics_invalid_response")


async def _read_page(
    client: httpx.AsyncClient, params: dict[str, str], byte_budget: int
) -> bytearray:
    client.cookies.clear()
    async with client.stream("GET", ENDPOINT, params=params) as response:
        if response.status_code != 200:
            raise AnalyticsImportError("analytics_http_error")
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise AnalyticsImportError("analytics_invalid_response")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > byte_budget:
                raise AnalyticsImportError("analytics_response_limit")
            body.extend(chunk)
    return body


@dataclass(frozen=True, slots=True)
class DailyAnalytics:
    totals: dict[str, object]
    identities: dict[str, object] | None
    organization_fingerprint: str | None


async def fetch_daily_analytics(
    day: date,
    admin_key: str,
    *,
    identity_mode: IdentityMode = "off",
    identity_key: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> DailyAnalytics:
    if not _ADMIN_KEY.fullmatch(admin_key):
        raise AnalyticsImportError("analytics_invalid_admin_key")
    if identity_mode == "hmac":
        try:
            if len(identity_key.encode()) < 32:
                raise AnalyticsImportError("analytics_invalid_identity_key")
        except UnicodeError:
            raise AnalyticsImportError("analytics_invalid_identity_key") from None

    # This runs in the dedicated collector job. HTTP debug traces may contain
    # upstream headers and cursors, including values echoed by a malformed API.
    previous_log_threshold = logging.root.manager.disable
    logging.disable(max(previous_log_threshold, logging.CRITICAL))
    try:
        async with (
            asyncio.timeout(REPORT_TIMEOUT),
            httpx.AsyncClient(
                headers={
                    "x-api-key": admin_key,
                    "anthropic-version": API_VERSION,
                    "user-agent": (
                        "cli-consumption (https://github.com/Guillaume-Lombardo/"
                        "cli-consumption)"
                    ),
                    "accept": "application/json",
                    "accept-encoding": "identity",
                },
                timeout=REQUEST_TIMEOUT,
                follow_redirects=False,
                trust_env=False,
                transport=transport,
            ) as client,
        ):
            return await _fetch_pages(
                client, day, admin_key, identity_mode, identity_key
            )
    except (httpx.HTTPError, TimeoutError):
        pass
    finally:
        logging.disable(previous_log_threshold)
    raise AnalyticsImportError("analytics_request_failed")


async def _fetch_pages(
    client: httpx.AsyncClient,
    day: date,
    admin_key: str,
    identity_mode: IdentityMode,
    identity_key: str,
) -> DailyAnalytics:
    day_label = day.isoformat()
    params = {"starting_at": day_label, "limit": str(PAGE_SIZE)}
    cursors: set[str] = set()
    organization: str | None = None
    seen_user_rows: set[bytes] = set()
    remaining_bytes = MAX_REPORT_BYTES
    totals = _Totals()
    users: dict[str, _Totals] = {}
    protected = (admin_key, identity_key) if identity_key else (admin_key,)

    for _ in range(MAX_PAGES):
        body = await _read_page(client, params, min(remaining_bytes, MAX_PAGE_BYTES))
        remaining_bytes -= len(body)
        page = _parse_page(body)
        if not page.data and (page.has_more or cursors):
            raise AnalyticsImportError("analytics_invalid_pagination")
        for record in page.data:
            if organization is None:
                organization = record.organization_id.lower()
            if (
                record.date[:10] != day_label
                or record.organization_id.lower() != organization
            ):
                raise AnalyticsImportError("analytics_invalid_response")
            models = {usage.model for usage in record.model_breakdown}
            if len(models) != len(record.model_breakdown) or any(
                secret in model for secret in protected for model in models
            ):
                raise AnalyticsImportError("analytics_invalid_response")
            if isinstance(record.actor, _UserActor):
                # The documented actor dimensions uniquely identify a user
                # row within a report. Retain only a transient digest.
                local, at, domain = record.actor.email_address.rpartition("@")
                dimensions = (
                    local + at + domain.lower(),
                    record.terminal_type,
                    record.customer_type,
                    record.subscription_type,
                    record.is_remote,
                )
                row_key = hashlib.sha256(json.dumps(dimensions).encode()).digest()
                if row_key in seen_user_rows:
                    raise AnalyticsImportError("analytics_invalid_pagination")
                seen_user_rows.add(row_key)
            totals.add(record)
            if len(totals.models) > MAX_MODELS:
                raise AnalyticsImportError("analytics_response_limit")

            if identity_mode != "off" and isinstance(record.actor, _UserActor):
                email = record.actor.email_address
                if not _EMAIL.fullmatch(email) or any(
                    secret in email for secret in protected
                ):
                    raise AnalyticsImportError("analytics_invalid_response")
                identity = email
                if identity_mode == "hmac":
                    digest = hmac.new(
                        identity_key.encode(),
                        f"claude-code-analytics\0{organization}\0{email.lower()}".encode(),
                        hashlib.sha256,
                    ).hexdigest()
                    identity = f"hmac-sha256:{digest}"
                users.setdefault(identity, _Totals()).add(record)

        cursor = page.next_page
        if not page.has_more and cursor is None:
            identities: dict[str, object] | None = (
                {
                    "mode": identity_mode,
                    "users": {key: counts.as_dict() for key, counts in users.items()},
                }
                if users
                else None
            )
            organization_fingerprint = (
                hashlib.sha256(
                    f"anthropic-console\0{organization}".encode()
                ).hexdigest()
                if organization is not None
                else None
            )
            return DailyAnalytics(
                totals.as_dict(), identities, organization_fingerprint
            )
        if (
            not page.has_more
            or cursor is None
            or cursor in cursors
            or any(secret in cursor for secret in protected)
        ):
            raise AnalyticsImportError("analytics_invalid_pagination")
        cursors.add(cursor)
        params["page"] = cursor
    raise AnalyticsImportError("analytics_response_limit")
