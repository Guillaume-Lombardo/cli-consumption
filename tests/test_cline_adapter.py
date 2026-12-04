from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from cli_consumption.adapters._shared import ProviderDataLimitError
from cli_consumption.adapters.cline import ClineAdapter

CANARY = "SECRET_CANARY_cline_do_not_export"


def _fixture(home: Path, *, suffix: str = "") -> None:
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    database = sqlite3.connect(sessions / "sessions.db")
    database.execute(
        "CREATE TABLE sessions (session_id TEXT, started_at TEXT, ended_at TEXT, "
        "updated_at TEXT, status TEXT, provider TEXT, model TEXT, cwd TEXT, "
        "workspace_root TEXT, metadata_json TEXT, messages_path TEXT)"
    )
    artifact = sessions / "cline-1" / "cline-1.messages.json"
    artifact.parent.mkdir()
    artifact.write_text(
        json.dumps(
            {
                "version": 1,
                "messages": [
                    {
                        "id": "u1",
                        "role": "user",
                        "content": [{"type": "text", "text": CANARY}],
                    },
                    {
                        "id": "a1",
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": CANARY},
                            {
                                "type": "tool_use",
                                "name": "editor",
                                "input": {"secret": CANARY},
                            },
                        ],
                        "metrics": {
                            "inputTokens": 12,
                            "cacheReadTokens": 2,
                            "cacheWriteTokens": 3,
                            "outputTokens": 4,
                        },
                    },
                    "malformed",
                ],
            }
        ),
        encoding="utf-8",
    )
    database.execute(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "cline-1",
            "2026-08-27T10:00:00Z",
            "2026-08-27T10:00:02Z",
            f"2026-08-27T10:00:02{suffix}Z",
            "completed",
            "anthropic",
            "claude-sonnet",
            "/srv/acme",
            "/srv/acme",
            json.dumps({"secret": CANARY}),
            str(artifact),
        ),
    )
    database.commit()
    database.close()


def test_collects_cline_metadata_and_discards_content(tmp_path: Path) -> None:
    home = tmp_path / "cline"
    _fixture(home)
    snapshot = ClineAdapter().collect([("laptop", home)], [("acme", "/srv/acme")])

    assert len(snapshot.conversations) == 1
    assert snapshot.conversations[0]["provider"] == "cline"
    assert snapshot.conversations[0]["project"] == "acme"
    assert snapshot.conversations[0]["input_tokens"] == 12
    assert snapshot.model_calls[0]["cached_input_tokens"] == 2
    assert snapshot.conversations[0]["output_tokens"] == 4
    assert snapshot.tool_calls[0]["tool_name"] == "editor"
    assert snapshot.malformed_records == 1
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_cline_skips_imported_sessions(tmp_path: Path) -> None:
    _fixture(tmp_path)
    with (
        closing(sqlite3.connect(tmp_path / "sessions" / "sessions.db")) as database,
        database,
    ):
        database.executemany(
            "INSERT INTO sessions SELECT ?, started_at, ended_at, updated_at, "
            "status, provider, model, cwd, workspace_root, ?, messages_path "
            "FROM sessions WHERE session_id = 'cline-1'",
            [
                (
                    "imported-session",
                    json.dumps(
                        {
                            "importedFrom": {
                                "tool": "codex",
                                "sourcePath": "/synthetic/private/source.jsonl",
                                "sourceSessionId": "synthetic-private-source-id",
                            }
                        }
                    ),
                ),
                (
                    "import-origin-session",
                    json.dumps(
                        {
                            "sessionHistoryOrigin": {
                                "mode": "import",
                                "trigger": "opencode",
                            }
                        }
                    ),
                ),
            ],
        )

    sources = [("laptop", tmp_path)]
    adapter = ClineAdapter()
    snapshot = adapter.collect(sources)

    assert [row["id"] for row in snapshot.conversations] == ["cline:cline-1"]
    assert len(snapshot.model_calls) == 1
    assert snapshot.malformed_records == 1
    assert snapshot.to_dict() == adapter.collect(sources).to_dict()
    payload = json.dumps(snapshot.to_dict())
    for private in (
        "sourcePath",
        "sourceSessionId",
        "/synthetic/private/source.jsonl",
        "synthetic-private-source-id",
        CANARY,
    ):
        assert private not in payload


@pytest.mark.parametrize(
    ("metadata_json", "malformed_records"),
    [
        (None, 1),
        (f"invalid JSON {CANARY}", 2),
        ("[]", 2),
        ("[" * 2000, 2),
        (json.dumps({"importedFrom": CANARY, "sessionHistoryOrigin": []}), 1),
        (json.dumps({"sessionHistoryOrigin": {"mode": "user"}}), 1),
    ],
)
def test_cline_keeps_native_sessions_with_missing_or_invalid_import_metadata(
    tmp_path: Path, metadata_json: str | None, malformed_records: int
) -> None:
    _fixture(tmp_path)
    with (
        closing(sqlite3.connect(tmp_path / "sessions" / "sessions.db")) as database,
        database,
    ):
        database.execute("UPDATE sessions SET metadata_json = ?", (metadata_json,))

    snapshot = ClineAdapter().collect([("laptop", tmp_path)])

    assert len(snapshot.conversations) == len(snapshot.model_calls) == 1
    assert snapshot.malformed_records == malformed_records
    assert CANARY not in json.dumps(snapshot.to_dict())


@pytest.mark.parametrize("metadata", [{"displayOnly": "true"}, ["displayOnly", True]])
def test_cline_ignores_display_only_assistant_messages(
    tmp_path: Path, metadata: object
) -> None:
    _fixture(tmp_path)
    artifact = tmp_path / "sessions" / "cline-1" / "cline-1.messages.json"
    record = json.loads(artifact.read_text(encoding="utf-8"))
    record["messages"][1]["metadata"] = metadata
    error_text = "synthetic private error"
    record["messages"].append(
        {
            "id": "error-1",
            "role": "assistant",
            "metadata": {"displayOnly": True, "displayRole": "error"},
            "modelInfo": {"id": "display-only-model"},
            "content": [
                {"type": "text", "text": error_text},
                {"type": "tool_use", "name": "display-only-tool"},
            ],
        }
    )
    artifact.write_text(json.dumps(record), encoding="utf-8")

    snapshot = ClineAdapter().collect([("laptop", tmp_path)])

    assert (
        snapshot.conversations[0]["model_calls"]
        == snapshot.turns[0]["model_calls"]
        == 1
    )
    assert snapshot.conversations[0]["input_tokens"] == 12
    assert len(snapshot.model_calls) == len(snapshot.tool_calls) == 1
    assert snapshot.model_calls[0]["model"] == "claude-sonnet"
    assert snapshot.tool_calls[0]["tool_name"] == "editor"
    payload = json.dumps(snapshot.to_dict())
    assert error_text not in payload
    assert CANARY not in payload


def test_cline_deduplicates_and_rejects_missing_source(tmp_path: Path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    _fixture(first)
    _fixture(second)
    snapshot = ClineAdapter().collect([("a", first), ("b", second)])
    assert snapshot.duplicate_conversations == 1
    assert len(snapshot.conversations) == 1
    with pytest.raises(ValueError, match="Missing Cline"):
        ClineAdapter().collect([("x", tmp_path / "missing")])


def test_cline_shares_artifact_bytes_across_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    _fixture(first)
    _fixture(second)
    artifact = first / "sessions" / "cline-1" / "cline-1.messages.json"
    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_READ_BYTES",
        artifact.stat().st_size + 1,
    )
    with pytest.raises(ProviderDataLimitError) as error:
        ClineAdapter().collect([("a", first), ("b", second)])
    assert str(error.value) == "provider_read_limit_exceeded"
    assert CANARY not in str(error.value)
