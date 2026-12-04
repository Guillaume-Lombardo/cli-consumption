from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from cli_consumption import models
from cli_consumption.adapters import _shared
from cli_consumption.adapters.copilot import CopilotAdapter
from cli_consumption.cli import app
from cli_consumption.dashboard import generate_dashboard
from cli_consumption.exporting import export_csv
from cli_consumption.snapshot_extraction import extract_snapshots
from cli_consumption.storage import create_database_engine, ingest_snapshot

CANARY = "fixture-secret-never-reported"
SESSION = "fixture-session"


def _event(kind: str, **data: Any) -> dict[str, Any]:
    return {"type": kind, "data": data}


def _recovery(attempts: list[dict[str, Any]]) -> dict[str, Any]:
    initial = len(attempts) == 1
    return _event(
        "session.permission_recovery",
        episodeId="ep-one",
        ownerSessionId=SESSION,
        status="recovering" if initial else "blocked",
        reason="permission_required" if initial else "repeated_attempt",
        attempts=attempts,
    )


def _attempt(call: str, ordinal: int, relation: str) -> dict[str, Any]:
    return {
        "attemptId": f"attempt-{ordinal}",
        "toolCallId": call,
        "relation": relation,
        "ordinal": ordinal,
        "disposition": "deferred" if ordinal == 1 else "blocked",
        "requestFingerprint": CANARY,
    }


def _journal_events() -> list[dict[str, Any]]:
    original = _attempt("call-original", 1, "initial")
    retry = _attempt("call-retry", 2, "retry")
    retry["requestFingerprint"] = f"distinct-{CANARY}"
    return [
        _event(
            "session.start",
            version=1,
            producer="copilot-agent",
            copilotVersion="1.0.119",
            sessionId=SESSION,
        ),
        _event("user.message", content=CANARY),
        _event(
            "tool.execution_start",
            toolCallId="call-original",
            turnId="turn-first",
            toolName="bash",
            arguments={"command": CANARY},
        ),
        _recovery([original.copy()]),
        _event(
            "tool.execution_complete",
            toolCallId="call-original",
            turnId="turn-first",
            success=False,
            result=CANARY,
        ),
        _event(
            "tool.execution_start",
            toolCallId="call-retry",
            turnId="turn-second",
            toolName="bash",
            arguments={"command": CANARY},
        ),
        _recovery([original, retry]),
        _event(
            "tool.execution_complete",
            toolCallId="call-retry",
            turnId="turn-second",
            success=False,
            error={"message": CANARY},
        ),
    ]


def _write(home: Path, events: list[dict[str, Any]]) -> Path:
    journal = home / "session-state" / SESSION / "events.jsonl"
    journal.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "id": f"event-{index}",
            "parentId": f"event-{index - 1}" if index else None,
            "timestamp": f"2026-12-03T08:00:{index:02}Z",
            **event,
        }
        for index, event in enumerate(events)
    ]
    journal.write_text("".join(json.dumps(record) + "\n" for record in records))
    return journal


def test_local_cli_retry_links_are_aggregate_only_and_deduplicate_copies(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    duplicate = tmp_path / "duplicate"
    _write(home, _journal_events())
    _write(duplicate, _journal_events())
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["retry-links", "--source", str(home), "--source", str(duplicate), "--json"],
    )
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "linked_user_turn_retries": None,
        "linked_permission_recovery_retries": 1,
        "journals_with_supported_prefix": 1,
        "unavailable_journals": 0,
        "observed_recovery_episodes": 1,
        "unresolved_recovery_episodes": 0,
    }
    assert not result.stderr
    assert not (tmp_path / "cli-consumption.sqlite").exists()
    assert all(
        value not in result.stdout + caplog.text
        for value in (
            CANARY,
            SESSION,
            "ep-one",
            "call-original",
            "attempt-1",
            str(home),
        )
    )
    human = runner.invoke(app, ["retry-links", "--source", str(home)])
    assert human.exit_code == 0
    assert "operational, independent of quality and productivity" in human.stdout
    assert "Linked user-turn retries  n/d" in human.stdout
    assert "Linked permission-recovery retries  1" in human.stdout


@pytest.mark.parametrize(
    "case",
    [
        "ordinary-repetition",
        "retry-model-and-rewind",
        "resume",
        "malformed-resume",
        "copy-with-other-owner",
        "copied-checkpoint",
        "forwarded-recovery",
        "another-version",
        "source-version-type",
        "multiple-predecessors",
        "missing-call",
        "same-call",
        "incomplete-review",
        "successful-predecessor",
        "contradictory-terminals",
        "terminal-turn-conflict",
        "seen-after-new-call",
        "cyclic-episodes",
        "self-parent",
        "disconnected-proof",
        "related-turn-id-missing",
        "unknown-fields",
        "duplicate-json-keys",
        "split-journal",
        "split-journal-checkpoint",
        "invalid-attempt-shape",
    ],
)
def test_retry_link_requires_a_unique_failed_predecessor(
    tmp_path: Path, case: str
) -> None:
    events = _journal_events()
    initial, retried = events[3]["data"], events[6]["data"]
    if case == "ordinary-repetition":
        events = [
            event for event in events if event["type"] != "session.permission_recovery"
        ]
    if case == "retry-model-and-rewind":
        events = [
            events[0],
            events[1],
            _event("session.snapshot_rewind", upToEventId="event-1"),
            _event("assistant.turn_retry", turnId="turn-first"),
            _event("user.message", content=CANARY, source="edited-draft"),
        ]
    if case == "resume":
        events.insert(1, _event("session.resume"))
    if case == "malformed-resume":
        marker = _event("session.resume")
        marker["checkpoint"] = 0
        events.insert(2, marker)
        events[3]["parentId"] = "event-1"
    if case == "copy-with-other-owner":
        events[0]["data"]["sessionId"] = "fork-session"
    if case == "copied-checkpoint":
        events[6]["checkpoint"] = True
    if case == "forwarded-recovery":
        events[6]["occurredAt"] = "2026-12-03T08:00:06Z"
    if case == "another-version":
        events[0]["data"]["copilotVersion"] = "2.0.0"
    if case == "source-version-type":
        events[0]["data"]["version"] = True
    if case == "multiple-predecessors":
        retried["attempts"].insert(1, _attempt("other-call", 2, "alternative"))
    if case == "missing-call":
        retried["attempts"][1].pop("toolCallId")
    if case == "same-call":
        retried["attempts"][1]["toolCallId"] = initial["attempts"][0]["toolCallId"]
    if case == "incomplete-review":
        initial["attempts"][0]["reviewIncomplete"] = True
    if case == "successful-predecessor":
        events[4]["data"]["success"] = True
    if case == "contradictory-terminals":
        events.insert(
            5,
            _event(
                "tool.execution_complete",
                toolCallId="call-original",
                turnId="turn-first",
                success=True,
            ),
        )
    if case == "terminal-turn-conflict":
        events[4]["data"]["turnId"] = "another-turn"
    if case == "seen-after-new-call":
        events[4], events[5] = events[5], events[4]
    if case == "cyclic-episodes":
        cycle = _recovery(
            [
                _attempt("call-retry", 1, "initial"),
                _attempt("call-original", 2, "retry"),
            ]
        )
        cycle["data"]["episodeId"] = "ep-cycle"
        events.append(cycle)
    if case == "self-parent":
        events[6]["parentId"] = "event-6"
    if case == "disconnected-proof":
        events[6]["parentId"] = "event-4"
    if case == "related-turn-id-missing":
        events[4]["data"].pop("turnId")
    if case == "unknown-fields":
        retried["attempts"][1].pop("relation")
        retried["attempts"][1]["retryOf"] = "call-original"
    if case in {"split-journal", "split-journal-checkpoint"}:
        link = _event(
            "session.journal_link", sessionId=SESSION, previousFile="events.1.jsonl"
        )
        link["checkpoint"] = case == "split-journal-checkpoint"
        events.append(link)
    if case == "invalid-attempt-shape":
        retried["attempts"][0]["reviewIncomplete"] = {"untrusted": CANARY}
    file = _write(tmp_path, events)
    if case == "duplicate-json-keys":
        file.write_text(
            file.read_text().replace(
                '"relation": "retry"', '"relation": "initial", "relation": "retry"'
            )
        )

    report = CopilotAdapter().inspect_retry_links([tmp_path])
    assert report["linked_permission_recovery_retries"] is None
    assert report["linked_user_turn_retries"] is None
    if case in {
        "malformed-resume",
        "another-version",
        "source-version-type",
        "duplicate-json-keys",
        "split-journal",
        "split-journal-checkpoint",
    }:
        assert report["unavailable_journals"] == 1
    elif case in {"ordinary-repetition", "retry-model-and-rewind", "resume"}:
        assert report["journals_with_supported_prefix"] == 1
        assert report["unresolved_recovery_episodes"] == 0
    else:
        assert report["unavailable_journals"] == 0
        assert report["unresolved_recovery_episodes"] == (
            2 if case == "cyclic-episodes" else 1
        )


@pytest.mark.parametrize(
    "owner",
    [pytest.param({}, id="missing"), pytest.param({"ownerAgentId": None}, id="null")],
)
def test_main_session_recovery_accepts_optional_owner_agent(
    tmp_path: Path, owner: dict[str, Any]
) -> None:
    events = _journal_events()
    for event in events:
        if event["type"] == "session.permission_recovery":
            event["data"].update(owner)
    _write(tmp_path, events)

    report = CopilotAdapter().inspect_retry_links([tmp_path])
    assert report["linked_permission_recovery_retries"] == 1
    assert report["observed_recovery_episodes"] == 1
    assert report["unresolved_recovery_episodes"] == 0


@pytest.mark.parametrize(
    ("kind", "envelope"),
    [
        pytest.param("session.resume", {"id": "event-6"}, id="duplicate-resume-id"),
        pytest.param("session.start", {}, id="repeated-session-start"),
        pytest.param("session.resume", {"data": None}, id="resume-without-data"),
        pytest.param(
            "session.resume", {"parentId": "missing-event"}, id="unrooted-resume"
        ),
    ],
)
def test_invalid_journal_boundary_makes_prefix_unavailable(
    tmp_path: Path, kind: str, envelope: dict[str, Any]
) -> None:
    events = _journal_events()
    data = events[0]["data"] if kind == "session.start" else {}
    _write(tmp_path, [*events, {**_event(kind, **data), **envelope}])

    report = CopilotAdapter().inspect_retry_links([tmp_path])
    assert report["linked_permission_recovery_retries"] is None
    assert report["journals_with_supported_prefix"] == 0
    assert report["unavailable_journals"] == 1
    assert report["observed_recovery_episodes"] == 0
    assert report["unresolved_recovery_episodes"] == 0


@pytest.mark.parametrize(
    ("envelope", "payload", "unresolved"),
    [
        ({}, {"ownerAgentId": "sub-agent"}, 2),
        ({}, {"episodeId": "bad episode id"}, 1),
        ({}, {"ownerSessionId": "foreign-session"}, 2),
        (
            {"occurredAt": "2026-12-03T08:00:08Z"},
            {
                "episodeId": "ep-one",
                "attempts": [
                    _attempt("call-retry", 1, "initial"),
                    _attempt("call-original", 2, "retry"),
                    _attempt("third", 3, "retry"),
                ],
            },
            1,
        ),
        ({"agentId": "sub-agent"}, {}, 2),
        ({"checkpoint": True}, {}, 2),
        ({}, {"status": "recovering"}, 2),
        ({}, {"reason": "permission_required"}, 2),
        ({"data": None}, {}, 1),
    ],
)
def test_invalid_recovery_blocks_all_journal_links(
    tmp_path: Path, envelope: dict[str, Any], payload: dict[str, Any], unresolved: int
) -> None:
    record = _recovery(
        [
            _attempt("call-retry", 1, "initial"),
            _attempt("call-original", 2, "retry"),
        ]
    )
    record["data"].update({"episodeId": "ep-conflict", **payload})
    record.update(envelope)
    _write(tmp_path, [*_journal_events(), record])

    report = CopilotAdapter().inspect_retry_links([tmp_path])
    assert report["linked_permission_recovery_retries"] is None
    assert report["journals_with_supported_prefix"] == 1
    assert report["unavailable_journals"] == 0
    assert report["observed_recovery_episodes"] == unresolved
    assert report["unresolved_recovery_episodes"] == unresolved


@pytest.mark.parametrize(
    ("envelope", "linked", "unresolved"),
    [
        pytest.param({}, 1, 1, id="unique-rooted-record"),
        pytest.param({"id": "event-6"}, None, 2, id="duplicate-recovery-id"),
        pytest.param({"parentId": {}}, None, 2, id="non-scalar-parent"),
        pytest.param({"parentId": "event-8"}, None, 2, id="self-parent"),
        pytest.param({"parentId": "missing-event"}, None, 2, id="missing-parent"),
    ],
)
def test_recovery_requires_unique_id_and_rooted_envelope(
    tmp_path: Path, envelope: dict[str, Any], linked: int | None, unresolved: int
) -> None:
    record = _recovery(
        [{**_attempt("unrelated-call", 1, "initial"), "attemptId": "other-attempt"}]
    )
    record["data"]["episodeId"] = "ep-other"
    _write(tmp_path, [*_journal_events(), {**record, **envelope}])

    report = CopilotAdapter().inspect_retry_links([tmp_path])
    assert report["linked_permission_recovery_retries"] == linked
    assert report["journals_with_supported_prefix"] == 1
    assert report["unavailable_journals"] == 0
    assert report["observed_recovery_episodes"] == 2
    assert report["unresolved_recovery_episodes"] == unresolved


def test_conflicting_same_session_copies_are_unavailable(tmp_path: Path) -> None:
    qualified = tmp_path / "qualified"
    other = tmp_path / "other"
    _write(qualified, _journal_events())
    _write(other, _journal_events()[:-1])
    adapter = CopilotAdapter()
    for roots in ([qualified, other], [other, qualified]):
        report = adapter.inspect_retry_links(roots)
        assert report["linked_permission_recovery_retries"] is None
        assert report["unavailable_journals"] == 1


def test_missing_source_error_omits_local_path(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        app, ["retry-links", "--source", str(tmp_path / CANARY), "--json"]
    )
    assert result.exit_code == 2
    assert not result.stdout
    assert json.loads(result.stderr) == {"error": "provider_source_unavailable"}
    assert CANARY not in result.stderr


@pytest.mark.parametrize(
    "variant", ["complete", "missing-terminal", "oversized", "foreign-owner"]
)
def test_same_episode_in_distinct_journals_is_unresolved(
    tmp_path: Path, variant: str
) -> None:
    native = tmp_path / "native"
    fork = tmp_path / "fork"
    _write(native, _journal_events())
    events = _journal_events()
    events[0]["data"]["sessionId"] = "fork-session"
    if variant != "foreign-owner":
        for event in events:
            if event["type"] == "session.permission_recovery":
                event["data"]["ownerSessionId"] = "fork-session"
    if variant == "oversized":
        events[6]["data"]["attempts"] *= 17
    _write(fork, events[:-1] if variant == "missing-terminal" else events)
    report = CopilotAdapter().inspect_retry_links([native, fork])
    assert report["linked_permission_recovery_retries"] is None
    assert report["unresolved_recovery_episodes"] == 2


def test_read_limit_preserves_observed_conflicting_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main = _write(tmp_path / "main", _journal_events())
    events = _journal_events()
    events[0]["data"]["sessionId"] = "other-session"
    for event in events:
        if event["type"] == "session.permission_recovery":
            event["data"]["ownerSessionId"] = "other-session"
    other = _write(tmp_path / "other", events)
    monkeypatch.setattr(
        _shared, "MAX_PROVIDER_READ_BYTES", main.stat().st_size + other.stat().st_size
    )
    with other.open("a") as journal:
        journal.write('{"type": "over-budget"}\n')

    report = CopilotAdapter().inspect_retry_links(
        [tmp_path / "main", tmp_path / "other"]
    )
    assert report["linked_permission_recovery_retries"] is None
    assert report["journals_with_supported_prefix"] == 1
    assert report["unavailable_journals"] == 1
    assert report["unresolved_recovery_episodes"] == 1


@pytest.mark.parametrize("terminal", ["no-turn-id", "no-data", "non-object"])
def test_unrelated_call_without_turn_id_does_not_hide_link(
    tmp_path: Path, terminal: str
) -> None:
    events = _journal_events()
    events.append(_event("tool.execution_start", toolCallId="other-call"))
    event = _event("tool.execution_complete", toolCallId="other-call", success=False)
    if terminal == "no-data":
        del event["data"]
    if terminal == "non-object":
        event["data"] = CANARY
    events.append(event)
    _write(tmp_path, events)
    assert (
        CopilotAdapter().inspect_retry_links([tmp_path])[
            "linked_permission_recovery_retries"
        ]
        == 1
    )


def test_partial_line_after_resume_does_not_hide_original_link(tmp_path: Path) -> None:
    file = _write(tmp_path, [*_journal_events(), _event("session.resume")])
    with file.open("a") as journal:
        journal.write('{"type": "unfinished"')
    report = CopilotAdapter().inspect_retry_links([tmp_path])
    assert report["linked_permission_recovery_retries"] == 1
    assert report["unavailable_journals"] == 0


@pytest.mark.parametrize("limit", ["records", "bytes", "partial-line"])
def test_unavailable_journal_preserves_other_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    healthy = _write(tmp_path / "healthy", _journal_events())
    events = _journal_events()
    events[0]["data"]["sessionId"] = "other-session"
    for event in events:
        if event["type"] == "session.permission_recovery":
            event["data"].update(ownerSessionId="other-session", episodeId="ep-other")
    if limit == "records":
        monkeypatch.setattr(models, "MAX_SNAPSHOT_RECORDS", len(events))
        events.append({**_event("other.event"), "checkpoint": True})
    other = _write(tmp_path / "other", events)
    if limit == "bytes":
        monkeypatch.setattr(
            _shared, "MAX_PROVIDER_READ_BYTES", healthy.stat().st_size + 1
        )
    if limit == "partial-line":
        with other.open("a") as journal:
            journal.write('{"type": "unfinished"')

    result = CliRunner().invoke(
        app,
        [
            "retry-links",
            "--source",
            str(tmp_path / "healthy"),
            "--source",
            str(tmp_path / "other"),
            "--json",
        ],
    )
    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert report["linked_permission_recovery_retries"] == 1
    assert report["journals_with_supported_prefix"] == 1
    assert report["unavailable_journals"] == 1


def test_normalized_storage_transfer_and_exports_omit_retry_data(
    tmp_path: Path,
) -> None:
    home = tmp_path / "input"
    _write(home, _journal_events())
    snapshot = CopilotAdapter().collect([("fixture-machine", home)])
    db = tmp_path / "test.sqlite"
    engine = create_database_engine(db)
    try:
        ingest_snapshot(engine, snapshot)
        outputs = [
            json.dumps(snapshot.to_dict()),
            json.dumps([item.to_dict() for item in extract_snapshots(db)]),
        ]
        for profile in (False, True):
            path = tmp_path / f"report-{profile}.html"
            generate_dashboard(engine, path, share_safe=profile)
            outputs.append(path.read_text())
        outputs.extend(
            path.read_text() for path in export_csv(engine, tmp_path / "csv")
        )
    finally:
        engine.dispose()

    for output in outputs:
        assert all(
            marker not in output
            for marker in (
                CANARY,
                "requestFingerprint",
                "ep-one",
                "attempt-1",
                "linked_permission_recovery_retries",
            )
        )
