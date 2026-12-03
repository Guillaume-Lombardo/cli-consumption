from __future__ import annotations

import hashlib
import ipaddress
import json
import time
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

from cli_consumption.models import CURRENT_SNAPSHOT_SCHEMA, Snapshot

MAX_UPLOAD_ATTEMPTS = 3
# Matches the collector's own request bound when it does not advertise one.
DEFAULT_MAX_REQUEST_BYTES = 32 * 1024 * 1024
# Room left for the JSON envelope around the records of one request.
_REQUEST_ENVELOPE_BYTES = 64 * 1024
RETRY_BACKOFF_SECONDS = (0.25, 0.5)
RETRYABLE_STATUS_CODES = frozenset({500, 502, 503, 504})


class SyncClient:
    """Reusable collector client with one capability negotiation per endpoint."""

    def __init__(
        self,
        endpoint: str,
        token: str | None = None,
        timeout: float = 60.0,
        *,
        allow_insecure: bool = False,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        _require_secure_endpoint(endpoint, allow_insecure=allow_insecure)
        self._endpoint = endpoint.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = client or httpx.Client(timeout=timeout)
        self._owns_client = client is None
        self._sleep = sleep
        self._capabilities_checked = False
        self._supports_idempotency = False
        self._max_request_bytes = DEFAULT_MAX_REQUEST_BYTES

    def __enter__(self) -> SyncClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    @property
    def max_request_bytes(self) -> int:
        """Return the negotiated upper bound for one snapshot request body."""
        self._negotiate_capabilities()
        return self._max_request_bytes

    def require_idempotent_uploads(self) -> None:
        """Fail before upload when replay receipts are unavailable."""
        self._negotiate_capabilities()
        if not self._supports_idempotency:
            raise IdempotencyUnsupportedError

    def send_snapshot(
        self,
        snapshot: Snapshot,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, int | str]:
        payload_to_send = Snapshot.from_dict(snapshot.to_dict()).to_dict()
        self._negotiate_capabilities()
        idempotency_key = _canonical_idempotency_key(
            str(uuid.uuid4()) if idempotency_key is None else idempotency_key
        )
        headers = {
            **self._headers,
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
        }
        # The exact bytes sent are the ones bounded by ``split_partial_snapshot``.
        body = _encode(payload_to_send)
        attempts = MAX_UPLOAD_ATTEMPTS if self._supports_idempotency else 1

        for attempt in range(attempts):
            try:
                response = self._client.post(
                    self._endpoint + "/api/v1/snapshots",
                    content=body,
                    headers=headers,
                )
            except httpx.TransportError:
                if attempt + 1 == attempts:
                    raise
                self._sleep(RETRY_BACKOFF_SECONDS[attempt])
                continue
            if (
                response.status_code in RETRYABLE_STATUS_CODES
                and attempt + 1 < attempts
            ):
                self._sleep(RETRY_BACKOFF_SECONDS[attempt])
                continue
            response.raise_for_status()
            return _validated_response(response.json())

        raise RuntimeError("Upload retry loop exhausted")  # pragma: no cover

    def _negotiate_capabilities(self) -> None:
        if self._capabilities_checked:
            return
        response = self._client.get(self._endpoint + "/api/v1/capabilities")
        if response.status_code == 404:
            self._capabilities_checked = True
            return
        response.raise_for_status()
        capabilities = response.json()
        self._supports_idempotency = _require_compatible_schema(capabilities)
        self._max_request_bytes = _advertised_request_bytes(capabilities)
        self._capabilities_checked = True


class IdempotencyUnsupportedError(RuntimeError):
    """The collector cannot safely replay a database upload."""


def split_partial_snapshot(snapshot: Snapshot, max_bytes: int) -> list[Snapshot]:
    """Split one partial batch into conversation-complete parts of bounded size.

    A partial snapshot never replaces a scope-owned subagent graph (ADR 0012), so
    each conversation is ingested independently. Copies sharing an external ID stay
    together with every child record and the child-owned relationships that point
    at them, so each part is ingested exactly as the whole batch would be. A
    complete snapshot, or one that already fits, is returned unchanged; a single
    conversation larger than the bound is sent alone and the collector decides.
    """
    if not snapshot.partial or _encoded_size(snapshot.to_dict()) <= max_bytes:
        return [snapshot]
    budget = max(1, max_bytes - _REQUEST_ENVELOPE_BYTES)
    groups: dict[str, dict[str, list[dict[str, Any]]]] = {}
    group_of_conversation: dict[str, str] = {}
    for conversation in snapshot.conversations:
        key = str(conversation["external_id"])
        group_of_conversation[str(conversation["id"])] = key
        groups.setdefault(key, {}).setdefault("conversations", []).append(conversation)
    unassigned: dict[str, list[dict[str, Any]]] = {}
    for name in _CHILD_COLLECTIONS:
        for record in getattr(snapshot, name):
            key = group_of_conversation.get(str(record["conversation_id"]))
            target = unassigned if key is None else groups[key]
            target.setdefault(name, []).append(record)
    for edge in snapshot.subagents:
        key = str(edge["child_thread_id"])
        target = groups.get(key, unassigned)
        target.setdefault("subagents", []).append(edge)

    parts: list[dict[str, list[dict[str, Any]]]] = [unassigned]
    used = sum(_records_size(records) for records in unassigned.values())
    for group in groups.values():
        size = sum(_records_size(records) for records in group.values())
        if used and used + size > budget:
            parts.append({})
            used = 0
        for name, records in group.items():
            parts[-1].setdefault(name, []).extend(records)
        used += size
    result: list[Snapshot] = []
    for index, part in enumerate(parts):
        piece = Snapshot(
            provider=snapshot.provider,
            malformed_records=snapshot.malformed_records if index == 0 else 0,
            duplicate_conversations=(
                snapshot.duplicate_conversations if index == 0 else 0
            ),
            partial=True,
        )
        for name, records in part.items():
            getattr(piece, name).extend(records)
        result.append(piece)
    return result


def snapshot_idempotency_key(snapshot: Snapshot) -> str:
    """Return a deterministic canonical UUIDv4 for one logical snapshot."""
    payload = Snapshot.from_dict(snapshot.to_dict()).to_dict()
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    digest = hashlib.sha256(b"cli-consumption:upload-db:v1\0" + canonical).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def send_snapshot(
    snapshot: Snapshot,
    endpoint: str,
    token: str | None = None,
    timeout: float = 60.0,
    *,
    allow_insecure: bool = False,
) -> dict[str, int | str]:
    with SyncClient(
        endpoint,
        token,
        timeout,
        allow_insecure=allow_insecure,
    ) as client:
        return client.send_snapshot(snapshot)


_CHILD_COLLECTIONS = (
    "turns",
    "model_calls",
    "tool_calls",
    "work_items",
    "context_samples",
    "turn_settings",
    "compaction_events",
)


def _encoded_size(payload: object) -> int:
    return len(_encode(payload))


def _encode(payload: object) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _records_size(records: list[dict[str, Any]]) -> int:
    # Each record also costs one separating comma in its collection array.
    return sum(_encoded_size(record) + 1 for record in records)


def _advertised_request_bytes(payload: object) -> int:
    value = payload.get("max_request_bytes") if isinstance(payload, dict) else None
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return DEFAULT_MAX_REQUEST_BYTES


def _validated_response(payload: object) -> dict[str, int | str]:
    if not isinstance(payload, dict):
        raise ValueError("Collector returned an invalid response")
    run_id = payload.get("run_id")
    if not isinstance(run_id, str) or not all(
        isinstance(payload.get(field), int)
        and not isinstance(payload.get(field), bool)
        and payload[field] >= 0
        for field in ("received", "written", "skipped")
    ):
        raise ValueError("Collector returned an invalid response")
    try:
        if str(uuid.UUID(run_id)) != run_id:
            raise ValueError
    except ValueError:
        raise ValueError("Collector returned an invalid response") from None
    return {
        "run_id": run_id,
        "received": payload["received"],
        "written": payload["written"],
        "skipped": payload["skipped"],
    }


def _canonical_idempotency_key(value: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, ValueError):
        raise ValueError("Invalid idempotency key") from None
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError("Invalid idempotency key")
    return value


def _require_secure_endpoint(endpoint: str, *, allow_insecure: bool) -> None:
    parsed = urlsplit(endpoint)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Collector URL must not contain credentials")
    if parsed.scheme == "https":
        return
    if parsed.scheme != "http" or parsed.hostname is None:
        raise ValueError("Collector endpoint must be an HTTP(S) URL")
    try:
        loopback = ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        loopback = parsed.hostname.lower() == "localhost"
    if not loopback and not allow_insecure:
        raise ValueError(
            "Remote collector requires HTTPS; pass --allow-insecure explicitly "
            "only on a trusted network"
        )


def _require_compatible_schema(payload: object) -> bool:
    if not isinstance(payload, dict):
        raise ValueError("Collector returned invalid capabilities")
    minimum = payload.get("snapshot_schema_min")
    maximum = payload.get("snapshot_schema_max")
    if (
        not isinstance(minimum, int)
        or isinstance(minimum, bool)
        or not isinstance(maximum, int)
        or isinstance(maximum, bool)
    ):
        raise ValueError("Collector returned invalid capabilities")
    if not minimum <= CURRENT_SNAPSHOT_SCHEMA <= maximum:
        raise ValueError("Collector does not support this snapshot schema")
    idempotency = payload.get("idempotent_snapshot_uploads", False)
    if not isinstance(idempotency, bool):
        raise ValueError("Collector returned invalid capabilities")
    return idempotency
