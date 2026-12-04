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
_MAX_PROJECTED_ATTEMPTS = 32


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
        if isinstance(attempts, list) and len(attempts) <= _MAX_PROJECTED_ATTEMPTS:
            data["attempts"] = [
                _scalar_fields(attempt, _ATTEMPT_FIELDS)
                if isinstance(attempt, dict)
                else None
                for attempt in attempts
            ]
        # Ownership is useful for ambiguity even when attempts are opaque.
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


def observed_retry_episodes(events: list[dict[str, Any]], session_id: str) -> set[str]:
    return {
        episode
        for event in events
        if event.get("type") == "session.permission_recovery"
        and is_original_retry_event(event)
        and isinstance(payload := event.get("data"), dict)
        and (episode := _owned_episode_id(payload, session_id)) is not None
    }


def _owned_episode_id(payload: dict[str, Any], session_id: str) -> str | None:
    if (
        payload.get("ownerSessionId") == session_id
        and payload.get("ownerAgentId") is None
    ):
        return _identifier(payload.get("episodeId"))
    return None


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


def _observations_link(
    observations: list[_Observation | None],
    starts: dict[str, list[tuple[int, str | None]]],
    terminals: dict[str, list[tuple[int, str | None, bool]]],
    identifier_episodes: Counter[tuple[str, str]],
    ancestry: dict[int, tuple[int, int]],
) -> tuple[str, str] | None:
    # Each non-checkpoint snapshot must independently agree about ownership.
    # An additional snapshot or prior candidate has no qualified predecessor.
    if len(observations) != 2:
        return None
    initial, retried = observations
    if initial is None or retried is None:
        return None
    if len(initial.attempts) != 1 or len(retried.attempts) != 2:
        return None
    first, second = retried.attempts
    if (
        first != initial.attempts[0]
        or first.identity == second.identity
        or first.call == second.call
        or identifier_episodes["toolCallId", first.call] != 1
        or identifier_episodes["toolCallId", second.call] != 1
        or identifier_episodes["attemptId", first.identity] != 1
        or identifier_episodes["attemptId", second.identity] != 1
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
    episodes: dict[str, list[_Observation | None]] = {}
    episode_identifiers: dict[str, set[tuple[str, str]]] = defaultdict(set)
    positions: dict[str, int] = {}
    children: dict[int, list[int]] = defaultdict(list)
    resumed_at: int | None = None
    opaque_attempts = False
    for position, event in enumerate(events):
        if not is_original_retry_event(event):
            if retry_resume_boundary(event):
                return None
            continue
        identity = _identifier(event.get("id"))
        if identity is None or identity in positions:
            return None
        kind = event.get("type")
        parent = _identifier(event.get("parentId"))
        if parent is not None and parent in positions:
            children[positions[parent]].append(position)
        positions[identity] = position
        if kind == "session.start" and position > 0:
            return None
        payload = event.get("data")
        if not isinstance(payload, dict):
            return None
        if retry_resume_boundary(event):
            resumed_at = position
            break
        if kind == "session.permission_recovery":
            episode = _owned_episode_id(payload, session_id)
            if episode is None:
                continue
            observations = episodes.setdefault(episode, [])
            raw_attempts = payload.get("attempts")
            if isinstance(raw_attempts, list):
                episode_identifiers[episode].update(
                    (field, identifier)
                    for attempt in raw_attempts
                    if isinstance(attempt, dict)
                    for field in ("toolCallId", "attemptId")
                    if (identifier := _identifier(attempt.get(field))) is not None
                )
            else:
                # This owned episode's call references cannot be ruled out
                # as competing claims on another episode in the journal.
                opaque_attempts = True
            attempts = _attempts(raw_attempts)
            expected = "recovering" if attempts and len(attempts) == 1 else "blocked"
            reason = (
                "permission_required"
                if expected == "recovering"
                else "repeated_attempt"
            )
            if (
                attempts is None
                or payload.get("status") != expected
                or payload.get("reason") != reason
            ):
                observations.append(None)
            else:
                observations.append(_Observation(position, attempts))
        elif kind in _TOOL_EVENTS:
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

    identifier_episodes = Counter(
        identifier
        for identifiers in episode_identifiers.values()
        for identifier in identifiers
    )
    ancestry = (
        _ancestry_intervals(children) if episodes or resumed_at is not None else {}
    )
    if resumed_at is not None and resumed_at not in ancestry:
        return None
    if opaque_attempts:
        return RetryCoverage(len(episodes), frozenset())
    links = frozenset(
        (episode, *link)
        for episode, observations in episodes.items()
        if (
            link := _observations_link(
                observations, starts, terminals, identifier_episodes, ancestry
            )
        )
        is not None
    )
    return RetryCoverage(len(episodes), links)
