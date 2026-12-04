"""Qualification of two-attempt Copilot CLI 1.0.119 permission episodes."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

_IDENTIFIER = re.compile(r"[A-Za-z0-9._:-]{1,512}", re.ASCII)
_EVENT_FIELDS = (
    "type",
    "id",
    "parentId",
    "agentId",
    "occurredAt",
    "ephemeral",
    "checkpoint",
)
_DATA_FIELDS = {
    "session.start": (
        "version",
        "producer",
        "sessionId",
        "copilotVersion",
        "detachedFromSpawningParentSessionId",
    ),
    "session.permission_recovery": (
        "episodeId",
        "ownerSessionId",
        "ownerAgentId",
        "status",
        "reason",
    ),
    "tool.execution_start": ("toolCallId", "turnId"),
    "tool.execution_complete": ("toolCallId", "turnId", "success"),
}
_ATTEMPT_FIELDS = (
    "attemptId",
    "toolCallId",
    "ordinal",
    "relation",
    "disposition",
    "reviewIncomplete",
)
_TOOL_EVENTS = {"tool.execution_start", "tool.execution_complete"}


def _scalar_fields(payload: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key in names:
        if key not in payload:
            continue
        value = payload[key]
        # Keep malformed values distinguishable from absent fields.
        fields[key] = (
            value
            if value is None
            or isinstance(value, int)
            or (isinstance(value, str) and len(value) <= 512)
            else Ellipsis
        )
    return fields


def retry_event_metadata(event: dict[str, Any]) -> dict[str, Any]:
    """Keep structural metadata only. Never read the request fingerprint."""
    header = _scalar_fields(event, _EVENT_FIELDS)
    kind, payload = event.get("type"), event.get("data")
    if not isinstance(kind, str):
        return header
    if not isinstance(payload, dict):
        if kind in _TOOL_EVENTS:
            header["data"] = {}
        return header
    data = _scalar_fields(payload, _DATA_FIELDS.get(kind, ()))
    if kind == "session.permission_recovery":
        attempts = payload.get("attempts")
        if isinstance(attempts, list) and 1 <= len(attempts) <= 2:
            data["attempts"] = [
                _scalar_fields(attempt, _ATTEMPT_FIELDS)
                if isinstance(attempt, dict)
                else None
                for attempt in attempts
            ]
    header["data"] = data
    return header


@dataclass(frozen=True, slots=True)
class _Attempt:
    identity: str
    call: str


@dataclass(frozen=True, slots=True)
class _Observation:
    position: int
    attempts: tuple[_Attempt, ...]


@dataclass(frozen=True, slots=True)
class RetryCoverage:
    episodes: int
    links: frozenset[tuple[str, str, str]]


def is_original_retry_event(event: dict[str, Any]) -> bool:
    return (
        event.get("agentId") is None
        and event.get("occurredAt") is None
        and event.get("ephemeral", False) is False
        and event.get("checkpoint", False) is False
    )


def retry_resume_boundary(event: dict[str, Any]) -> bool:
    # Validate the marker after stopping. An invalid envelope must never let
    # following records inherit the original header's producer version.
    return event.get("type") == "session.resume"


def observed_retry_episodes(events: list[dict[str, Any]]) -> set[str]:
    return {
        episode
        for event in events
        if event.get("type") == "session.permission_recovery"
        and isinstance(payload := event.get("data"), dict)
        and (episode := _identifier(payload.get("episodeId"))) is not None
    }


def _identifier(value: object) -> str | None:
    if isinstance(value, str) and _IDENTIFIER.fullmatch(value):
        return value
    return None


def _attempts(value: object) -> tuple[_Attempt, ...] | None:
    if not isinstance(value, list) or not 1 <= len(value) <= 2:
        return None

    attempts: list[_Attempt] = []
    for ordinal, payload in enumerate(value, 1):
        if not isinstance(payload, dict):
            return None
        identity = _identifier(payload.get("attemptId"))
        call = _identifier(payload.get("toolCallId"))
        if (
            identity is None
            or call is None
            or type(payload.get("ordinal")) is not int
            or payload["ordinal"] != ordinal
            or payload.get("reviewIncomplete", False) is not False
            or payload.get("relation") != ("initial" if ordinal == 1 else "retry")
            or payload.get("disposition") != ("deferred" if ordinal == 1 else "blocked")
        ):
            return None
        attempts.append(_Attempt(identity, call))
    return tuple(attempts)


def _recovery_snapshot(
    event: dict[str, Any], session_id: str
) -> tuple[str, tuple[_Attempt, ...]] | None:
    payload = event.get("data")
    if (
        not is_original_retry_event(event)
        or not isinstance(payload, dict)
        or payload.get("ownerSessionId") != session_id
        or payload.get("ownerAgentId") is not None
    ):
        return None
    episode = _identifier(payload.get("episodeId"))
    attempts = _attempts(payload.get("attempts"))
    if episode is None or attempts is None:
        return None
    expected = (
        ("recovering", "permission_required")
        if len(attempts) == 1
        else ("blocked", "repeated_attempt")
    )
    if (payload.get("status"), payload.get("reason")) != expected:
        return None
    return episode, attempts


def _observations_link(
    observations: list[_Observation],
    starts: dict[str, list[tuple[int, str | None]]],
    terminals: dict[str, list[tuple[int, str | None, bool]]],
    unique_identifiers: set[tuple[str, str]],
    ancestry: dict[int, tuple[int, int]],
) -> tuple[str, str] | None:
    # An additional snapshot or prior candidate has no qualified predecessor.
    if len(observations) != 2:
        return None
    initial, retried = observations
    if len(initial.attempts) != 1 or len(retried.attempts) != 2:
        return None
    first, second = retried.attempts
    if (
        first != initial.attempts[0]
        or first.identity == second.identity
        or first.call == second.call
        or ("toolCallId", first.call) not in unique_identifiers
        or ("toolCallId", second.call) not in unique_identifiers
        or ("attemptId", first.identity) not in unique_identifiers
        or ("attemptId", second.identity) not in unique_identifiers
    ):
        return None
    first_start = starts.get(first.call, [])
    second_start = starts.get(second.call, [])
    first_end = terminals.get(first.call, [])
    second_end = terminals.get(second.call, [])
    if not (
        len(first_start) == len(second_start) == len(first_end) == len(second_end) == 1
        and first_start[0][1] is not None
        and second_start[0][1] is not None
        and first_start[0][1] == first_end[0][1]
        and second_start[0][1] == second_end[0][1]
        and first_end[0][2]
        and second_end[0][2]
        and first_start[0][0]
        < initial.position
        < first_end[0][0]
        < second_start[0][0]
        < retried.position
        < second_end[0][0]
    ):
        return None
    chain = (
        first_start[0][0],
        initial.position,
        first_end[0][0],
        second_start[0][0],
        retried.position,
        second_end[0][0],
    )
    if not all(
        parent in ancestry
        and child in ancestry
        and ancestry[parent][0] < ancestry[child][0] < ancestry[parent][1]
        for parent, child in pairwise(chain)
    ):
        return None
    return second.call, first.call


def _ancestry_intervals(children: dict[int, list[int]]) -> dict[int, tuple[int, int]]:
    # Iterative depth-first numbering keeps all ancestor checks linear in the
    # journal size even when many candidates share a long prefix.
    entered: dict[int, int] = {}
    intervals: dict[int, tuple[int, int]] = {}
    stack = [(0, False)]
    while stack:
        position, leaving = stack.pop()
        if leaving:
            intervals[position] = (entered[position], len(entered))
        else:
            entered[position] = len(entered)
            stack.append((position, True))
            stack.extend((child, False) for child in children.get(position, []))
    return intervals


def summarize_retry_links(
    events: list[dict[str, Any]], session_id: str
) -> RetryCoverage | None:
    if not events:
        return None
    header = events[0]
    data = header.get("data")
    if (
        header.get("type") != "session.start"
        or not isinstance(data, dict)
        or _identifier(session_id) is None
        or data.get("sessionId") != session_id
        or type(data.get("version")) is not int
        or data["version"] != 1
        or data.get("copilotVersion") != "1.0.119"
        or data.get("producer") != "copilot-agent"
        or data.get("detachedFromSpawningParentSessionId") is not None
        or not is_original_retry_event(header)
        or header.get("parentId", Ellipsis) is not None
    ):
        return None

    starts: dict[str, list[tuple[int, str | None]]] = defaultdict(list)
    terminals: dict[str, list[tuple[int, str | None, bool]]] = defaultdict(list)
    episodes: dict[str, list[_Observation]] = defaultdict(list)
    positions: dict[str, int] = {}
    children: dict[int, list[int]] = defaultdict(list)
    resumed_at: int | None = None
    invalid_recovery = False
    for position, event in enumerate(events):
        kind = event.get("type")
        identity = _identifier(event.get("id"))
        if kind == "session.permission_recovery":
            recovery = _recovery_snapshot(event, session_id)
            if recovery is None or identity is None or identity in positions:
                invalid_recovery = True
            else:
                episode, attempts = recovery
                episodes[episode].append(_Observation(position, attempts))
        if not is_original_retry_event(event):
            if retry_resume_boundary(event):
                return None
            continue
        if identity is None or identity in positions:
            if kind == "session.permission_recovery":
                continue
            return None
        parent = _identifier(event.get("parentId"))
        if parent is not None and parent in positions:
            children[positions[parent]].append(position)
        positions[identity] = position
        if kind == "session.start" and position > 0:
            return None
        payload = event.get("data")
        if not isinstance(payload, dict) and kind != "session.permission_recovery":
            return None
        if retry_resume_boundary(event):
            resumed_at = position
            break
        if kind in _TOOL_EVENTS and isinstance(payload, dict):
            call = _identifier(payload.get("toolCallId"))
            turn = _identifier(payload.get("turnId"))
            if call is None:
                continue
            if kind == "tool.execution_start":
                starts[call].append((position, turn))
            else:
                terminals[call].append(
                    (position, turn, payload.get("success") is False)
                )

    ancestry = (
        _ancestry_intervals(children) if episodes or resumed_at is not None else {}
    )
    if resumed_at is not None and resumed_at not in ancestry:
        return None
    if invalid_recovery or any(
        observation.position not in ancestry
        for observations in episodes.values()
        for observation in observations
    ):
        return RetryCoverage(len(observed_retry_episodes(events)), frozenset())
    identifier_counts: Counter[tuple[str, str]] = Counter()
    for observations in episodes.values():
        identifiers: set[tuple[str, str]] = set()
        for observation in observations:
            for attempt in observation.attempts:
                identifiers.add(("attemptId", attempt.identity))
                identifiers.add(("toolCallId", attempt.call))
        identifier_counts.update(identifiers)
    unique_identifiers = {
        identifier for identifier, count in identifier_counts.items() if count == 1
    }
    links = frozenset(
        (episode, *link)
        for episode, observations in episodes.items()
        if (
            link := _observations_link(
                observations, starts, terminals, unique_identifiers, ancestry
            )
        )
        is not None
    )
    return RetryCoverage(len(episodes), links)
