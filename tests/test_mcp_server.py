from __future__ import annotations

import json
import sys
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from report_fixtures import CANARY, PATH_CANARY, _Builder, tokens
from typer.testing import CliRunner

from cli_consumption.cli import app
from cli_consumption.storage import create_database_engine, ingest_snapshot

# Run the actual CLI under a socket and DNS guard for every contract test.
_OFFLINE_CLI = """
import socket
import sys

def offline(event, args):
    if (event == "socket.__new__" and args[1] in (socket.AF_INET, socket.AF_INET6)
            or event.startswith(("socket.getaddr", "socket.gethost"))):
        print("unexpected_network_access", file=sys.stderr)
        raise RuntimeError("network_disabled")

sys.addaudithook(offline)
from cli_consumption.cli import app
app()
"""
_WINDOW = {"days": 2, "end_date": "2026-01-03"}
_METRICS = {
    "cache_rate",
    "calls",
    "conversations",
    "estimated_cost",
    "flags",
    "priced_calls",
    "token_semantics",
    "tokens",
    "turns",
    "unpriced_calls",
}
_TOKENS = {
    "input",
    "cache_read",
    "cache_write",
    "uncached_input",
    "output",
    "reasoning",
    "visible_output",
    "unattributed",
    "total",
}


@pytest.fixture
def database(tmp_path: Path) -> Path:
    build = _Builder()
    codex = build.conversation(
        "codex",
        "alpha",
        project="project-alpha",
        machine="machine-private",
        models=["openai/gpt-5", "gpt-5.3-codex", "unknown-model"],
        started_at="2026-01-01T10:00:00Z",
        ended_at="2026-03-12T10:00:00Z",
    )
    for day in range(70):
        timestamp = (date(2026, 1, 1) + timedelta(days=day)).isoformat() + "T10:00:00Z"
        model = {0: "openai/gpt-5", 1: "unknown-model"}.get(day, "gpt-5.3-codex")
        build.call(
            "codex",
            codex,
            turn_id=None,
            timestamp=timestamp,
            model=model,
            usage=tokens(uncached=100, visible=50),
        )
        build.tool("codex", codex, timestamp=timestamp)
    build.snapshot("codex").tool_calls[0]["outer_tool_name"] = "private-outer-tool"
    build.snapshot("codex").tool_calls[1]["tool_name"] = "read_file"

    claude = build.conversation(
        "claude-code",
        "beta",
        project=PATH_CANARY,
        machine="machine-private",
        models=["anthropic/claude-sonnet-4-6"],
        started_at="2026-01-02T11:00:00Z",
        ended_at="2026-01-02T11:00:00Z",
    )
    build.call(
        "claude-code",
        claude,
        turn_id=None,
        timestamp="2026-01-02T11:00:00Z",
        model="anthropic/claude-sonnet-4-6",
        usage=tokens(uncached=50, visible=10),
    )
    build.tool("claude-code", claude, timestamp="2026-01-02T11:00:00Z")
    build.snapshot("claude-code").tool_calls[0]["tool_name"] = "home/private/tool"

    dateless = build.conversation(
        "codex",
        "dateless",
        project="project-alpha",
        machine="machine-private",
        models=[],
        started_at=None,
        ended_at=None,
    )
    build.tool("codex", dateless, timestamp="2026-01-02T12:00:00Z")
    # Syntactically valid label equal to the raw external ID of another conversation.
    build.snapshot("codex").tool_calls[-1]["tool_name"] = f"{CANARY}-alpha"
    build.turn("codex", dateless, "turn-only", started_at="2026-01-02T12:01:00Z")
    build.tool("codex", dateless, timestamp="2026-01-02T12:01:00Z")
    build.snapshot("codex").tool_calls[-1]["tool_name"] = f"{CANARY}-turn-only"
    path = tmp_path / "usage.sqlite"
    engine = create_database_engine(path)
    try:
        for snapshot in build.snapshots.values():
            ingest_snapshot(engine, snapshot)
    finally:
        engine.dispose()
    return path.rename(tmp_path / "private database #%.sqlite")


@asynccontextmanager
async def _session(database: Path, *, share_safe: bool = False):
    args = ["-c", _OFFLINE_CLI, "mcp", "--database", str(database)]
    if share_safe:
        args.append("--share-safe")
    stderr_path = database.with_suffix(".stderr")
    with stderr_path.open("w+", encoding="utf-8") as stderr:
        async with (
            stdio_client(
                StdioServerParameters(command=sys.executable, args=args), errlog=stderr
            ) as (reader, writer),
            ClientSession(
                reader, writer, read_timeout_seconds=timedelta(seconds=10)
            ) as client,
        ):
            await client.initialize()
            yield client
        stderr.seek(0)
        assert stderr.read() == ""


def _text(result: types.CallToolResult) -> str:
    assert len(result.content) == 1
    item = result.content[0]
    assert isinstance(item, types.TextContent)
    return item.text


async def _call(
    client: ClientSession, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    result = await client.call_tool(name, args)
    assert not result.isError, _text(result)
    text = _text(result)
    assert result.structuredContent is not None
    assert result.structuredContent == json.loads(text)
    for prohibited in (
        CANARY,
        PATH_CANARY,
        "home/private",
        "machine-private",
        "private database",
        "private-outer-tool",
        "c" * 64,
    ):
        assert prohibited not in text
    assert len(result.model_dump_json().encode()) <= 16 * 1024
    return result.structuredContent


def _assert_metrics(metrics: dict[str, Any]) -> None:
    assert metrics.keys() == _METRICS
    assert metrics["tokens"].keys() == _TOKENS
    assert all(type(count) is int for count in metrics["tokens"].values())
    for count_field in (
        "calls",
        "conversations",
        "turns",
        "priced_calls",
        "unpriced_calls",
    ):
        assert type(metrics[count_field]) is int
    assert set(metrics["flags"]) <= {
        "conversation-aggregate",
        "context-snapshot",
        "tokens-unavailable",
        "partial-tokens",
    }
    assert set(metrics["token_semantics"]) <= {
        "additive",
        "conversation-aggregate",
        "context-snapshot",
        "unavailable",
    }
    for field in ("estimated_cost", "cache_rate"):
        assert metrics[field] is None or isinstance(metrics[field], float)


@pytest.mark.anyio
async def test_stdio_usage_contract_and_read_only_database(database: Path) -> None:
    before = database.read_bytes()
    async with _session(database) as client:
        tools = (await client.list_tools()).tools
        assert {tool.name for tool in tools} == {
            "usage_summary",
            "usage_by",
            "top_tools",
            "provider_status",
        }
        for tool in tools:
            assert tool.annotations and tool.annotations.readOnlyHint
            assert not tool.annotations.openWorldHint
            assert tool.inputSchema["additionalProperties"] is False
            assert tool.outputSchema is not None
            assert tool.outputSchema["additionalProperties"] is False
        summary = await _call(client, "usage_summary", _WINDOW)
        assert summary.keys() == {"totals", "window", "pricing", "notice", "share_safe"}
        assert summary["share_safe"] is False
        assert summary["window"] == {
            "since": "2026-01-01T00:00:00.000000+00:00",
            "until": "2026-01-03T00:00:00.000000+00:00",
        }
        assert "not billing data" in summary["notice"]
        assert summary["pricing"].keys() == {
            "currency",
            "effective_date",
            "basis",
            "notice",
            "override_version",
            "version",
        }
        assert summary["pricing"]["currency"] == "USD"
        assert summary["pricing"]["override_version"] is None
        _assert_metrics(summary["totals"])
        assert summary["totals"]["calls"] == 3
        assert summary["totals"]["conversations"] == 2
        assert summary["totals"]["tokens"]["total"] == 360
        assert summary["totals"]["estimated_cost"] > 0
        assert summary["totals"]["priced_calls"] == 2
        assert summary["totals"]["unpriced_calls"] == 1
        filtered = await _call(
            client, "usage_summary", {**_WINDOW, "provider": "claude"}
        )
        assert filtered["totals"]["calls"] == 1
        assert filtered["totals"]["tokens"]["total"] == 60

        for dimension, labels in {
            "model": {"openai/gpt-5", "unknown-model", "anthropic/claude-sonnet-4-6"},
            "provider": {"codex", "claude"},
            "project": {"project-alpha", "project-hidden-2"},
            "day": {"2026-01-01", "2026-01-02"},
        }.items():
            result = await _call(client, "usage_by", {**_WINDOW, "by": dimension})
            assert result.keys() == summary.keys() | {"by", "rows", "truncated"}
            assert result["totals"] == summary["totals"]
            assert result["by"] == dimension
            assert result["truncated"] is False
            assert {row["label"] for row in result["rows"]} == labels
            for row in result["rows"]:
                _assert_metrics({k: v for k, v in row.items() if k != "label"})
            if dimension in ("provider", "project"):
                assert max(row["conversations"] for row in result["rows"]) == 1

        top = await _call(client, "top_tools", _WINDOW)
        assert top == {
            "rows": [
                {"label": "exec_command", "calls": 1},
                {"label": "tool-hidden-2", "calls": 1},
                {"label": "read_file", "calls": 1},
                {"label": "tool-hidden-4", "calls": 1},
                {"label": "tool-hidden-5", "calls": 1},
            ],
            "truncated": False,
            "window": summary["window"],
            "share_safe": False,
        }
        filtered_top = await _call(
            client, "top_tools", {**_WINDOW, "provider": "codex"}
        )
        assert filtered_top["rows"] == [
            {"label": "exec_command", "calls": 1},
            {"label": "read_file", "calls": 1},
            {"label": "tool-hidden-3", "calls": 1},
            {"label": "tool-hidden-4", "calls": 1},
        ]
        status = await _call(client, "provider_status", {"provider": "claude-code"})
        assert status == {
            "providers": [
                {
                    "provider": "claude",
                    "support": "supported",
                    "token_semantics": "additive",
                    "has_data": True,
                }
            ],
            "share_safe": False,
        }
        status = await _call(client, "provider_status", {"provider": "gemini"})
        assert status["providers"][0]["has_data"] is False
        assert (await _call(client, "usage_summary", {}))["window"]["until"].startswith(
            (datetime.now(UTC).date() + timedelta(days=1)).isoformat()
        )
    assert database.read_bytes() == before


@pytest.mark.anyio
async def test_stdio_share_safe_and_result_limits(database: Path) -> None:
    async with _session(database, share_safe=True) as client:
        for dimension in ("project", "model"):
            result = await _call(client, "usage_by", {**_WINDOW, "by": dimension})
            assert result["share_safe"] is True
            assert all(
                row["label"].startswith(f"{dimension}-") for row in result["rows"]
            )
        top = await _call(
            client, "top_tools", {**_WINDOW, "provider": "codex", "limit": 1}
        )
        assert top["rows"] == [{"label": "tool-1", "calls": 1}]
        assert top["truncated"] is True
        arguments = {"by": "day", "days": 90, "end_date": "2026-03-12"}
        large = await client.call_tool("usage_by", {**arguments, "limit": 50})
        assert large.isError and _text(large) == "result_limit_exceeded"
        limited = await _call(client, "usage_by", arguments)
        assert len(limited["rows"]) == 20
        assert limited["totals"]["calls"] == 71
        assert limited["truncated"] is True


@pytest.mark.anyio
async def test_stdio_rejects_malformed_arguments_without_echo(database: Path) -> None:
    async with _session(database) as client:
        for name, args in (
            ("usage_summary", {"days": "7"}),
            ("usage_summary", {"days": 7.0}),
            ("usage_summary", {"days": True}),
            ("usage_summary", {"days": 0}),
            ("usage_summary", {"days": 10**80}),
            ("usage_summary", {"end_date": "0001-01-01"}),
            ("usage_summary", {"end_date": "2026-02-31"}),
            ("usage_summary", {"end_date": CANARY}),
            ("usage_summary", {"provider": f"codex' OR '{CANARY}'='1"}),
            ("usage_summary", {"project": CANARY}),
            ("usage_by", {"by": {"value": CANARY}}),
            ("usage_by", {}),
            ("top_tools", {"limit": 51}),
            ("provider_status", {"days": 1}),
            ("provider_status", {"provider": [CANARY]}),
        ):
            error = await client.call_tool(name, args)
            assert error.isError and _text(error) == "invalid_arguments"
        error = await client.call_tool(CANARY, {})
        assert error.isError and _text(error) == "unknown_tool"


@pytest.mark.parametrize("kind", ["missing", "uninitialized", "remote", "sqlite_uri"])
def test_mcp_rejects_unavailable_databases(tmp_path: Path, kind: str) -> None:
    file = tmp_path / f"{CANARY}.sqlite"
    if kind == "uninitialized":
        file.touch()
    database = {
        "missing": str(file),
        "uninitialized": str(file),
        "remote": f"postgresql://{CANARY}@example.invalid/usage",
        "sqlite_uri": f"{file.as_uri()}?mode=rwc",
    }[kind]
    result = CliRunner().invoke(app, ["mcp", "--database", database])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert CANARY not in result.stderr
    assert "mcp_unavailable" in result.stderr
    if kind == "uninitialized":
        assert file.read_bytes() == b""
    else:
        assert not file.exists()
