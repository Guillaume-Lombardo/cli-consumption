from __future__ import annotations

import builtins
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, cast

import pytest
import typer
import uvicorn
from click.utils import strip_ansi
from collection_helpers import patch_collection
from storage_helpers import read_table
from test_aider_adapter import analytics
from typer.testing import CliRunner

from cli_consumption.adapters import registry
from cli_consumption.adapters._shared import (
    MAX_PROVIDER_JSONL_LINE_BYTES,
    ProviderDataLimitError,
)
from cli_consumption.adapters.base import UnsupportedProviderFormat
from cli_consumption.adapters.registry import AdapterSpec
from cli_consumption.cli import CollectionFailure, app
from cli_consumption.commands import _collection
from cli_consumption.commands import server as server_commands
from cli_consumption.models import Snapshot, SnapshotValidationError
from cli_consumption.storage import (
    create_database_engine,
    initialize_database,
)

runner = CliRunner()


@pytest.mark.parametrize(
    "arguments",
    [
        ("--version",),
        ("--help",),
        ("report", "--help"),
        ("snapshot", "create", "--help"),
    ],
)
def test_cli_information_does_not_load_runtime_dependencies(
    arguments: tuple[str, ...],
) -> None:
    probe = """
import sys

from cli_consumption.launcher import main

forbidden = (
    "sqlalchemy", "pydantic", "pydantic_core", "fastapi", "uvicorn",
    "alembic", "cli_consumption.adapters",
)

try:
    main()
finally:
    loaded = sorted(
        name for name in sys.modules
        if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden)
    )
    assert not loaded, loaded
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", probe, *arguments],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout


def test_cli_preserves_public_option_and_collection_imports() -> None:
    from cli_consumption.cli import BatchStreams, GitRepoOption, IncrementalIngestion
    from cli_consumption.commands import collection

    assert GitRepoOption is collection.GitRepoOption
    assert BatchStreams is _collection.BatchStreams
    assert IncrementalIngestion is _collection.IncrementalIngestion


def normalized_cli_output(output: str) -> str:
    """Remove terminal formatting and wrapping from CLI output assertions."""
    return " ".join(strip_ansi(output).split())


def test_provider_status_is_explicit() -> None:
    result = runner.invoke(app, ["providers"])
    assert result.exit_code == 0
    assert "all      auto-detect" in result.stdout
    assert "aider    supported" in result.stdout
    assert "amazon-q supported" in result.stdout
    assert "amp      supported" in result.stdout
    assert "codex    supported" in result.stdout
    assert "copilot  supported" in result.stdout
    assert "continue supported" in result.stdout
    assert "crush    supported" in result.stdout
    assert "cursor   supported" in result.stdout
    assert "gemini   supported" in result.stdout
    assert "goose    supported" in result.stdout
    assert "grok     supported" in result.stdout
    assert "claude   supported" in result.stdout
    assert "cline    supported" in result.stdout
    assert "kilo     supported" in result.stdout
    assert "kimi     supported" in result.stdout
    assert "mistral-vibe supported" in result.stdout
    assert "opencode supported" in result.stdout
    assert "openhands supported" in result.stdout
    assert "pi       supported" in result.stdout
    assert "plandex  supported" in result.stdout
    assert "qwen     supported" in result.stdout

    help_result = runner.invoke(app, ["providers", "--help"])
    assert help_result.exit_code == 0
    assert "supported CLI adapters" in normalized_cli_output(help_result.stdout)
    assert "planned" not in help_result.stdout.lower()


@pytest.mark.parametrize(
    ("failure", "expected_code", "expected_message"),
    [
        (
            "provider_limit",
            "provider_limit_exceeded",
            "data exceeds collection safety limits",
        ),
        (
            "snapshot_limit",
            "provider_limit_exceeded",
            "data exceeds collection safety limits",
        ),
        (
            "format",
            "provider_format_incompatible",
            "data format is incompatible",
        ),
        (
            "snapshot",
            "invalid_snapshot",
            "produced an invalid metadata snapshot",
        ),
        (
            "unexpected",
            "provider_collection_failed",
            "collection failed",
        ),
    ],
)
def test_collect_classifies_privacy_safe_errors_in_human_and_json_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    expected_code: str,
    expected_message: str,
) -> None:
    canary = "PROMPT_SECRET_CANARY"

    class FailingAdapter:
        name = "synthetic"

        def collect(
            self,
            sources: list[tuple[str, Path]],
            project_mappings: list[tuple[str, str]],
        ) -> Snapshot:
            if failure == "provider_limit":
                raise ProviderDataLimitError(canary)
            if failure == "snapshot_limit":
                raise SnapshotValidationError("snapshot_too_large")
            if failure == "format":
                raise UnsupportedProviderFormat(canary)
            if failure == "snapshot":
                raise SnapshotValidationError(canary)
            raise ValueError(canary)

    spec = AdapterSpec("synthetic", FailingAdapter, ".synthetic", ("marker",))
    monkeypatch.setattr(_collection, "resolve_adapter_spec", lambda _: spec)
    monkeypatch.setattr(_collection, "has_provider_data", lambda *_, **__: True)
    arguments = [
        "collect",
        "--provider",
        "synthetic",
        "--source",
        f"machine={tmp_path}",
        "--database",
        str(tmp_path / "usage.sqlite"),
    ]

    human = runner.invoke(app, arguments)
    machine = runner.invoke(app, [*arguments, "--json"])

    assert human.exit_code == machine.exit_code == 2
    assert expected_message in human.stderr
    assert json.loads(machine.stdout) == {
        "error": {"code": expected_code, "provider": "synthetic"},
        "ingestions": [],
    }
    assert machine.stderr == ""
    assert canary not in human.output + machine.output


def test_collect_classifies_snapshot_rejected_during_ingestion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canary = "PROMPT_SECRET_CANARY"
    spec = _collection.resolve_adapter_spec("codex")
    assert spec is not None
    monkeypatch.setattr(
        _collection,
        "_plan_collection",
        lambda *_, **__: (
            [
                _collection._PlannedCollection(
                    spec, [], Snapshot(provider="codex"), False
                )
            ],
            [],
        ),
    )

    def reject_snapshot(*_args: object, **_kwargs: object) -> None:
        raise SnapshotValidationError(canary)

    monkeypatch.setattr(_collection, "ingest_snapshot", reject_snapshot)
    arguments = ["collect", "--database", str(tmp_path / "usage.sqlite")]

    human = runner.invoke(app, arguments)
    machine = runner.invoke(app, [*arguments, "--json"])

    assert human.exit_code == machine.exit_code == 2
    assert "produced an invalid metadata snapshot" in human.stderr
    assert json.loads(machine.stdout) == {
        "error": {"code": "invalid_snapshot", "provider": "codex"},
        "ingestions": [],
    }
    assert canary not in human.output + machine.output


def test_provider_json_is_deterministic_and_does_not_leak_diagnostic_errors(
    tmp_path: Path, monkeypatch
) -> None:
    canary = "PROMPT_SECRET_CANARY"
    marker = tmp_path / "marker"
    marker.write_text(canary, encoding="utf-8")

    class LeakyAdapter:
        name = "synthetic"

        def collect(
            self,
            sources: list[tuple[str, Path]],
            project_mappings: list[tuple[str, str]],
        ) -> Snapshot:
            content = (sources[0][1] / "marker").read_text(encoding="utf-8")
            raise ValueError(f"{sources[0][1]}: {content}")

    spec = AdapterSpec("synthetic", LeakyAdapter, str(tmp_path), ("marker",))
    monkeypatch.setattr(registry, "ADAPTER_SPECS", (spec,))

    first = runner.invoke(app, ["providers", "--json"])
    second = runner.invoke(app, ["providers", "--json"])

    assert first.exit_code == 0, first.output
    assert first.stdout == second.stdout
    assert json.loads(first.stdout) == {
        "schema_version": 3,
        "providers": [
            {
                "aliases": [],
                "issues": ["inspection-failed"],
                "name": "synthetic",
                "status": "degraded",
                "support": "supported",
                "token_semantics": "unavailable",
            }
        ],
    }
    assert canary not in first.stdout
    assert str(tmp_path) not in first.stdout
    assert first.stderr == ""


def test_version_and_unsupported_provider_are_explicit(tmp_path: Path) -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip()

    result = runner.invoke(
        app,
        ["collect", "--provider", "unknown", "--database", str(tmp_path / "db")],
    )
    assert result.exit_code == 2
    assert "not implemented yet" in result.output


def test_sync_reports_missing_optional_dependencies_without_a_traceback(
    monkeypatch,
) -> None:
    real_import = builtins.__import__

    def import_without_sync(name, *args, **kwargs):
        if name == "cli_consumption.sync":
            raise ModuleNotFoundError("No module named 'httpx'", name="httpx")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_sync)
    result = runner.invoke(app, ["sync", "--endpoint", "https://collector.test"])

    assert result.exit_code == 2
    assert "cli-consumption[sync]" in normalized_cli_output(result.output)
    assert "Traceback" not in result.output

    json_result = runner.invoke(
        app,
        ["sync", "--endpoint", "https://collector.test", "--json"],
    )
    assert json_result.exit_code == 2
    assert json.loads(json_result.stdout) == {
        "complete": False,
        "error": {"code": "sync_dependency_missing"},
        "synchronizations": [],
    }
    assert json_result.stderr == ""


def test_sync_reuses_one_client_and_reports_generic_partial_failure(
    monkeypatch,
) -> None:
    canary = "PROMPT_SECRET_CANARY"
    snapshots = [
        Snapshot(provider="codex", duplicate_conversations=2),
        Snapshot(provider="claude", malformed_records=1),
    ]
    observed: dict[str, Any] = {"created": 0, "providers": [], "closed": False}

    class FakeSyncClient:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            observed["created"] += 1

        def __enter__(self):
            return self

        def __exit__(self, *_args: object) -> None:
            observed["closed"] = True

        def send_snapshot(self, snapshot: Snapshot) -> dict[str, int | str]:
            observed["providers"].append(snapshot.provider)
            if snapshot.provider == "claude":
                raise ValueError(f"/private/provider/path: {canary}")
            return {"run_id": "run-1", "received": 0, "written": 0, "skipped": 0}

    patch_collection(monkeypatch, lambda *_args: snapshots)
    monkeypatch.setattr("cli_consumption.sync.SyncClient", FakeSyncClient)

    result = runner.invoke(app, ["sync", "--endpoint", "https://collector.test"])

    assert result.exit_code == 2
    assert "Remote ingestion codex run-1" in result.output
    assert "0 malformed, 2 duplicates" in normalized_cli_output(result.output)
    assert "Remote ingestion claude failed" in normalized_cli_output(result.output)
    assert "partially completed: 1 succeeded, 1 failed" in normalized_cli_output(
        result.output
    )
    assert canary not in result.output
    assert "/private/" not in result.output
    assert observed == {
        "created": 1,
        "providers": ["codex", "claude"],
        "closed": True,
    }


def test_sync_json_is_deterministic_and_reports_partial_diagnostics(
    monkeypatch,
) -> None:
    canary = "PROMPT_SECRET_CANARY"
    snapshots = [
        Snapshot(provider="codex", duplicate_conversations=2),
        Snapshot(provider="claude", malformed_records=1),
        Snapshot(provider="gemini"),
    ]

    class FakeSyncClient:
        def __init__(self, *_args: object, **_kwargs: object) -> None: ...

        def __enter__(self):
            return self

        def __exit__(self, *_args: object) -> None: ...

        def send_snapshot(self, snapshot: Snapshot) -> dict[str, int | str]:
            if snapshot.provider == "claude":
                raise ValueError(f"/private/provider/path: {canary}")
            return {
                "run_id": f"run-{snapshot.provider}",
                "received": 3,
                "written": 2,
                "skipped": 1,
            }

    patch_collection(monkeypatch, lambda *_args: snapshots)
    monkeypatch.setattr("cli_consumption.sync.SyncClient", FakeSyncClient)

    first = runner.invoke(
        app, ["sync", "--endpoint", "https://collector.test", "--json"]
    )
    second = runner.invoke(
        app, ["sync", "--endpoint", "https://collector.test", "--json"]
    )

    assert first.exit_code == second.exit_code == 2
    assert first.stdout == second.stdout
    assert json.loads(first.stdout) == {
        "complete": False,
        "synchronizations": [
            {
                "duplicates": 2,
                "malformed": 0,
                "provider": "codex",
                "received": 3,
                "run_id": "run-codex",
                "skipped": 1,
                "status": "succeeded",
                "written": 2,
            },
            {
                "duplicates": 0,
                "error": {"code": "remote_sync_failed"},
                "malformed": 1,
                "provider": "claude",
                "status": "failed",
            },
            {
                "duplicates": 0,
                "malformed": 0,
                "provider": "gemini",
                "received": 3,
                "run_id": "run-gemini",
                "skipped": 1,
                "status": "succeeded",
                "written": 2,
            },
        ],
    }
    assert first.stderr == ""
    assert canary not in first.stdout
    assert "/private/" not in first.stdout


def test_sync_json_reports_complete_success(monkeypatch) -> None:
    snapshot = Snapshot(
        provider="codex",
        malformed_records=1,
        duplicate_conversations=2,
    )

    class FakeSyncClient:
        def __init__(self, *_args: object, **_kwargs: object) -> None: ...

        def __enter__(self):
            return self

        def __exit__(self, *_args: object) -> None: ...

        def send_snapshot(self, _snapshot: Snapshot) -> dict[str, int | str]:
            return {
                "run_id": "run-1",
                "received": 4,
                "written": 3,
                "skipped": 1,
            }

    patch_collection(monkeypatch, lambda *_args: [snapshot])
    monkeypatch.setattr("cli_consumption.sync.SyncClient", FakeSyncClient)

    result = runner.invoke(
        app, ["sync", "--endpoint", "https://collector.test", "--json"]
    )

    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "complete": True,
        "synchronizations": [
            {
                "duplicates": 2,
                "malformed": 1,
                "provider": "codex",
                "received": 4,
                "run_id": "run-1",
                "skipped": 1,
                "status": "succeeded",
                "written": 3,
            }
        ],
    }


def test_sync_client_setup_errors_are_generic_in_human_and_json_output(
    monkeypatch,
) -> None:
    canary = "PROMPT_SECRET_CANARY"

    class FailingSyncClient:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise ValueError(f"/private/provider/path: {canary}")

    patch_collection(
        monkeypatch,
        lambda *_args: [Snapshot(provider="codex")],
    )
    monkeypatch.setattr("cli_consumption.sync.SyncClient", FailingSyncClient)

    human = runner.invoke(app, ["sync", "--endpoint", "https://collector.test"])
    machine = runner.invoke(
        app, ["sync", "--endpoint", "https://collector.test", "--json"]
    )

    assert human.exit_code == machine.exit_code == 2
    assert "Remote synchronization failed" in human.stderr
    assert json.loads(machine.stdout) == {
        "complete": False,
        "error": {"code": "remote_sync_failed"},
        "synchronizations": [],
    }
    combined = human.output + machine.output
    assert canary not in combined
    assert "/private/" not in combined


def test_sync_collection_errors_are_generic_in_human_and_json_output(
    monkeypatch,
) -> None:
    canary = "PROMPT_SECRET_CANARY"

    def fail_collection(*_args: object) -> list[Snapshot]:
        raise ValueError(f"/private/provider/path: {canary}")

    patch_collection(monkeypatch, fail_collection)

    human = runner.invoke(app, ["sync", "--endpoint", "https://collector.test"])
    machine = runner.invoke(
        app, ["sync", "--endpoint", "https://collector.test", "--json"]
    )

    assert human.exit_code == machine.exit_code == 2
    assert "Local provider collection failed" in human.stderr
    assert json.loads(machine.stdout) == {
        "complete": False,
        "error": {"code": "local_collection_failed"},
        "synchronizations": [],
    }
    combined = human.output + machine.output
    assert canary not in combined
    assert "/private/" not in combined


def test_sync_preserves_classified_privacy_safe_collection_errors(monkeypatch) -> None:
    failure = CollectionFailure(
        "codex",
        "invalid_snapshot",
        "Provider 'codex' produced an invalid metadata snapshot.",
    )

    def fail_collection(*_args: object) -> list[Snapshot]:
        raise failure

    patch_collection(monkeypatch, fail_collection)

    human = runner.invoke(app, ["sync", "--endpoint", "https://collector.test"])
    machine = runner.invoke(
        app, ["sync", "--endpoint", "https://collector.test", "--json"]
    )

    assert human.exit_code == machine.exit_code == 2
    assert "produced an invalid metadata snapshot" in human.stderr
    assert json.loads(machine.stdout) == {
        "complete": False,
        "error": {"code": "invalid_snapshot"},
        "synchronizations": [],
    }
    assert machine.stderr == ""


def test_sync_strict_refuses_the_complete_batch_before_transport(monkeypatch) -> None:
    snapshots = [
        Snapshot(provider="codex"),
        Snapshot(
            provider="claude",
            malformed_records=1,
            duplicate_conversations=2,
        ),
    ]
    created = False

    class UnusedSyncClient:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            nonlocal created
            created = True

    patch_collection(monkeypatch, lambda *_args: snapshots)
    monkeypatch.setattr("cli_consumption.sync.SyncClient", UnusedSyncClient)

    result = runner.invoke(
        app,
        [
            "sync",
            "--endpoint",
            "https://collector.test",
            "--strict",
            "--json",
        ],
    )

    assert result.exit_code == 2
    assert created is False
    assert json.loads(result.stdout) == {
        "complete": False,
        "error": {"code": "malformed_records"},
        "synchronizations": [
            {
                "duplicates": 0,
                "malformed": 0,
                "provider": "codex",
                "status": "refused",
            },
            {
                "duplicates": 2,
                "malformed": 1,
                "provider": "claude",
                "status": "refused",
            },
        ],
    }


def test_serve_reports_incomplete_installation_without_a_traceback(
    monkeypatch,
) -> None:
    real_import = builtins.__import__

    def import_without_server(name, *args, **kwargs):
        if name == "uvicorn":
            raise ModuleNotFoundError("No module named 'uvicorn'", name="uvicorn")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_server)
    result = runner.invoke(app, ["serve"])

    assert result.exit_code == 2
    assert "reinstall cli-consumption" in normalized_cli_output(result.output)
    assert "Traceback" not in result.output


def test_serve_disposes_engine_when_server_stops_or_fails(monkeypatch) -> None:
    class FakeEngine:
        disposed = False

        def dispose(self) -> None:
            self.disposed = True

    engine = FakeEngine()
    observed: dict[str, object] = {}

    def run(app, **kwargs) -> None:
        observed.update(app=app, **kwargs)
        raise RuntimeError("server stopped")

    monkeypatch.setattr(server_commands, "_open_database", lambda _database: engine)
    monkeypatch.setattr(
        "cli_consumption.api.create_app", lambda _engine, _token, **_kwargs: "app"
    )
    monkeypatch.setattr("uvicorn.run", run)

    result = runner.invoke(app, ["serve"])

    assert result.exit_code == 1
    assert engine.disposed is True
    assert observed == {
        "app": "app",
        "host": "127.0.0.1",
        "port": 8765,
        "access_log": False,
    }


def test_serve_passes_separate_reporting_credentials(monkeypatch) -> None:
    class FakeEngine:
        def dispose(self) -> None: ...

    observed: dict[str, object] = {}

    def create(_engine, ingestion, **kwargs):
        observed.update(ingestion=ingestion, **kwargs)
        return "application"

    monkeypatch.setenv("INGEST_VALUE", "ingest-value")
    monkeypatch.setenv("READ_VALUE", "read-value")
    monkeypatch.setenv("EXPORT_VALUE", "export-value")
    monkeypatch.setenv("LAYOUT_VALUE", "layout-value")
    monkeypatch.setattr(
        server_commands, "_open_database", lambda _database: FakeEngine()
    )
    monkeypatch.setattr("cli_consumption.api.create_app", create)
    monkeypatch.setattr("uvicorn.run", lambda *_args, **_kwargs: None)

    result = runner.invoke(
        app,
        [
            "serve",
            "--token-env",
            "INGEST_VALUE",
            "--read-token-env",
            "READ_VALUE",
            "--export-token-env",
            "EXPORT_VALUE",
            "--layout-token-env",
            "LAYOUT_VALUE",
        ],
    )

    assert result.exit_code == 0
    assert observed == {
        "ingestion": "ingest-value",
        "read_token": "read-value",
        "export_token": "export-value",
        "layout_token": "layout-value",
        "budgets": None,
    }


def test_serve_front_launches_bundled_dashboard_with_transient_credentials(
    monkeypatch, tmp_path: Path
) -> None:
    class FakeEngine:
        disposed = False

        def dispose(self) -> None:
            self.disposed = True

    class FakeProcess:
        pass

    engine = FakeEngine()
    process = FakeProcess()
    observed: dict[str, object] = {}

    def create(_engine, ingestion, **kwargs):
        observed["application_tokens"] = {"ingestion": ingestion, **kwargs}
        return "application"

    @contextmanager
    def materialize():
        yield tmp_path

    def start(node, runtime, environment):
        observed.update(node=node, runtime=runtime, environment=environment)
        return process

    def supervise(uvicorn, application, child, **kwargs):
        observed.update(
            uvicorn=uvicorn,
            application=application,
            child=child,
            supervision=kwargs,
        )

    dashboard_canary = "CANARY_DASHBOARD_VALUE_09c1"
    monkeypatch.delenv("CLI_CONSUMPTION_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setenv("CANARY_UNRELATED_SECRET", "must-not-be-forwarded")
    monkeypatch.setattr(server_commands, "_open_database", lambda _database: engine)
    monkeypatch.setattr("cli_consumption.api.create_app", create)
    monkeypatch.setattr("cli_consumption.frontend.find_node_runtime", lambda: "/node")
    monkeypatch.setattr(
        "cli_consumption.frontend.materialize_frontend_runtime", materialize
    )
    monkeypatch.setattr("cli_consumption.frontend.start_frontend", start)
    monkeypatch.setattr(server_commands, "_supervise_servers", supervise)

    result = runner.invoke(app, ["serve", "--front"], input=f"{dashboard_canary}\n")

    assert result.exit_code == 0
    assert engine.disposed is True
    assert dashboard_canary not in result.output
    assert observed["node"] == "/node"
    assert observed["runtime"] == tmp_path
    assert observed["application"] == "application"
    assert observed["child"] is process
    environment = observed["environment"]
    assert isinstance(environment, dict)
    assert "CANARY_UNRELATED_SECRET" not in environment
    assert environment["CLI_CONSUMPTION_DASHBOARD_PASSWORD"] == dashboard_canary
    assert environment["CLI_CONSUMPTION_API_URL"] == "http://127.0.0.1:8765"
    assert environment["CLI_CONSUMPTION_DASHBOARD_ORIGIN"] == ("http://127.0.0.1:3000")
    tokens = observed["application_tokens"]
    assert isinstance(tokens, dict)
    assert tokens["read_token"] == environment["CLI_CONSUMPTION_READ_TOKEN"]
    assert tokens["export_token"] == environment["CLI_CONSUMPTION_EXPORT_TOKEN"]
    assert tokens["layout_token"] == environment["CLI_CONSUMPTION_LAYOUT_TOKEN"]


@pytest.mark.parametrize(
    "arguments",
    [
        ["serve", "--front", "--front-host", ".".join(["0", "0", "0", "0"])],
        ["serve", "--front", "--port", "3000"],
        ["serve", "--front", "--front-port", "70000"],
    ],
)
def test_serve_front_rejects_unsafe_or_conflicting_listeners(
    arguments: list[str],
) -> None:
    result = runner.invoke(app, arguments)

    assert result.exit_code == 2
    assert "Traceback" not in result.output


def test_serve_front_stops_api_when_dashboard_exits(monkeypatch, capsys) -> None:
    class FakeServer:
        should_exit = False

        def run(self) -> None:
            while not self.should_exit:
                time.sleep(0.001)

    class ExitedProcess:
        def poll(self) -> int:
            return 1

    server = FakeServer()
    process = cast(subprocess.Popen[bytes], ExitedProcess())
    stopped: list[subprocess.Popen[bytes]] = []
    monkeypatch.setattr(uvicorn, "Config", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(uvicorn, "Server", lambda _config: server)

    with pytest.raises(typer.Exit) as caught:
        server_commands._supervise_servers(
            uvicorn,
            "application",
            process,
            host="127.0.0.1",
            port=8765,
            stop_frontend=stopped.append,
        )

    assert caught.value.exit_code == 1
    assert server.should_exit is True
    assert stopped == [process]
    assert "dashboard server stopped unexpectedly" in capsys.readouterr().err


def test_serve_treats_an_empty_optional_layout_token_as_unconfigured(
    monkeypatch,
) -> None:
    class FakeEngine:
        def dispose(self) -> None: ...

    observed: dict[str, object] = {}

    def create(_engine, ingestion, **kwargs):
        observed.update(ingestion=ingestion, **kwargs)
        return "application"

    monkeypatch.setenv("INGEST_VALUE", "ingest-value")
    monkeypatch.setenv("READ_VALUE", "read-value")
    monkeypatch.setenv("EXPORT_VALUE", "export-value")
    monkeypatch.setenv("LAYOUT_VALUE", "")
    monkeypatch.setattr(
        server_commands, "_open_database", lambda _database: FakeEngine()
    )
    monkeypatch.setattr("cli_consumption.api.create_app", create)
    monkeypatch.setattr("uvicorn.run", lambda *_args, **_kwargs: None)

    result = runner.invoke(
        app,
        [
            "serve",
            "--token-env",
            "INGEST_VALUE",
            "--read-token-env",
            "READ_VALUE",
            "--export-token-env",
            "EXPORT_VALUE",
            "--layout-token-env",
            "LAYOUT_VALUE",
        ],
    )

    assert result.exit_code == 0
    assert observed == {
        "ingestion": "ingest-value",
        "read_token": "read-value",
        "export_token": "export-value",
        "layout_token": None,
        "budgets": None,
    }


def test_postgres_reports_missing_optional_dependencies_without_a_traceback(
    tmp_path: Path, monkeypatch
) -> None:
    real_import = builtins.__import__

    def import_without_postgres(name, *args, **kwargs):
        if name == "psycopg":
            raise ModuleNotFoundError("No module named 'psycopg'", name="psycopg")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_postgres)
    result = runner.invoke(
        app,
        [
            "export",
            "--database",
            "postgresql+psycopg://usage@db/cli_consumption",
            "--output",
            str(tmp_path / "reports"),
        ],
    )

    assert result.exit_code == 2
    assert "cli-consumption[postgres]" in normalized_cli_output(result.output)
    assert "Traceback" not in result.output


def test_retention_is_a_preview_unless_apply_is_explicit(tmp_path: Path) -> None:
    database = tmp_path / "retention.sqlite"
    engine = create_database_engine(database)
    initialize_database(engine)
    engine.dispose()

    preview = runner.invoke(
        app,
        [
            "retention",
            "--keep-days",
            "30",
            "--database",
            str(database),
        ],
    )
    assert preview.exit_code == 0, preview.output
    assert "Preview retention" in preview.stdout

    applied = runner.invoke(
        app,
        [
            "retention",
            "--keep-days",
            "30",
            "--database",
            str(database),
            "--apply",
        ],
    )
    assert applied.exit_code == 0, applied.output
    assert "Applied retention" in applied.stdout

    machine = runner.invoke(
        app,
        [
            "retention",
            "--keep-days",
            "30",
            "--database",
            str(database),
            "--json",
        ],
    )
    assert machine.exit_code == 0, machine.output
    assert json.loads(machine.stdout) == {
        "applied": False,
        "conversations": 0,
        "cutoff": json.loads(machine.stdout)["cutoff"],
        "git_commits": 0,
        "ingestion_runs": 0,
        "statusline_quota_observations": 0,
        "metric_intervals": 0,
        "vendor_claude_code_days": 0,
        "subagents": 0,
    }


def test_collects_github_copilot_cli(tmp_path: Path) -> None:
    home = tmp_path / "copilot"
    events = home / "session-state" / "session-1" / "events.jsonl"
    events.parent.mkdir(parents=True)
    events.write_text(
        json.dumps(
            {
                "id": "start-1",
                "timestamp": "2026-08-27T10:00:00Z",
                "parentId": None,
                "type": "session.start",
                "data": {
                    "sessionId": "session-1",
                    "version": 1,
                    "producer": "copilot-agent",
                    "copilotVersion": "1.0.80",
                    "startTime": "2026-08-27T10:00:00Z",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "copilot",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "copilot.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion copilot" in result.stdout
    assert "1 written" in result.stdout


def test_collects_grok_build(tmp_path: Path) -> None:
    home = tmp_path / "grok"
    session_dir = home / "sessions" / "%2Fproject" / "grok-cli"
    session_dir.mkdir(parents=True)
    (session_dir / "summary.json").write_text(
        json.dumps(
            {
                "info": {"id": "grok-cli", "cwd": "/project"},
                "created_at": "2026-08-27T10:00:00Z",
                "updated_at": "2026-08-27T10:00:01Z",
                "num_messages": 0,
                "current_model_id": "grok-4.6-build",
            }
        ),
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "grok",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "grok.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion grok" in result.stdout
    assert "1 written" in result.stdout


def test_collects_continue_cli(tmp_path: Path) -> None:
    home = tmp_path / "continue"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "session-1.json").write_text(
        json.dumps(
            {
                "sessionId": "session-1",
                "workspaceDirectory": "/project",
                "history": [
                    {
                        "message": {"role": "user", "content": "synthetic"},
                        "contextItems": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "continue",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "continue.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion continue" in result.stdout
    assert "1 written" in result.stdout


def test_collects_mistral_vibe_cli(tmp_path: Path) -> None:
    home = tmp_path / "vibe"
    session_dir = home / "logs" / "session" / "session_cli"
    session_dir.mkdir(parents=True)
    (session_dir / "meta.json").write_text(
        json.dumps(
            {
                "session_id": "vibe-cli",
                "start_time": "2026-08-27T10:00:00Z",
                "stats": {"steps": 0},
            }
        ),
        encoding="utf-8",
    )
    (session_dir / "messages.jsonl").write_text(
        json.dumps({"role": "user", "message_id": "message-cli"}) + "\n",
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "mistral-vibe",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "mistral-vibe.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion mistral-vibe" in result.stdout
    assert "1 written" in result.stdout


def test_collects_openhands_cli(tmp_path: Path) -> None:
    home = tmp_path / "openhands"
    conversation = home / "conversations" / "openhands-cli"
    events = conversation / "events"
    events.mkdir(parents=True)
    (conversation / "base_state.json").write_text(
        json.dumps(
            {
                "id": "openhands-cli",
                "execution_status": "idle",
                "stats": {"usage_to_metrics": {}},
            }
        ),
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "openhands",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "openhands.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion openhands" in result.stdout
    assert "1 written" in result.stdout


def test_collects_kilo_code(tmp_path: Path) -> None:
    home = tmp_path / "kilo"
    home.mkdir()
    connection = sqlite3.connect(home / "kilo.db")
    connection.executescript(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL
        );
        CREATE TABLE message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        CREATE TABLE part (
            id TEXT PRIMARY KEY,
            message_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        """
    )
    connection.execute("INSERT INTO session VALUES ('ses_cli', 1000, 2000)")
    connection.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        ("msg_cli", "ses_cli", 1000, 1000, json.dumps({"role": "user"})),
    )
    connection.commit()
    connection.close()

    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "kilo",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "kilo.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion kilo" in result.stdout
    assert "1 written" in result.stdout


def test_collects_crush(tmp_path: Path) -> None:
    home = tmp_path / "project"
    data = home / ".crush"
    data.mkdir(parents=True)
    connection = sqlite3.connect(data / "crush.db")
    connection.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, parent_session_id TEXT,
            prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        CREATE TABLE messages (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL,
            parts TEXT NOT NULL, model TEXT,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        INSERT INTO sessions VALUES ('crush-cli', NULL, 0, 0, 1000, 2000);
        """
    )
    connection.commit()
    connection.close()

    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "crush",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "crush.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion crush" in result.stdout
    assert "1 written" in result.stdout


def test_collects_cursor_cli(tmp_path: Path) -> None:
    home = tmp_path / "cursor"
    session_id = "11111111-2222-3333-4444-555555555555"
    transcript = (
        home
        / "projects"
        / "srv-work-project"
        / "agent-transcripts"
        / session_id
        / f"{session_id}.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        '{"role":"user","message":{"content":[{"type":"text",'
        '"text":"<user_query>synthetic</user_query>"}]}}\n',
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "cursor",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "cursor.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion cursor" in result.stdout
    assert "1 written" in result.stdout

    all_result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "all",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "all.sqlite"),
        ],
    )
    assert all_result.exit_code == 0, all_result.output
    assert all_result.stdout.count("Ingestion ") == 1
    assert "Ingestion cursor" in all_result.stdout


def test_collects_goose(tmp_path: Path) -> None:
    home = tmp_path / "goose"
    home.mkdir()
    connection = sqlite3.connect(home / "sessions.db")
    connection.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, working_dir TEXT NOT NULL,
            created_at TIMESTAMP, updated_at TIMESTAMP,
            provider_name TEXT, model_config_json TEXT
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, message_id TEXT, session_id TEXT NOT NULL,
            role TEXT NOT NULL, content_json TEXT NOT NULL,
            created_timestamp INTEGER NOT NULL, metadata_json TEXT
        );
        CREATE TABLE usage_ledger (
            id INTEGER PRIMARY KEY, session_id TEXT NOT NULL,
            created_timestamp INTEGER NOT NULL, model TEXT,
            input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER,
            cache_read_tokens INTEGER, cache_write_tokens INTEGER,
            is_compaction INTEGER DEFAULT 0
        );
        INSERT INTO sessions VALUES (
            'goose-cli', '/project', '2026-08-25T10:00:00Z',
            '2026-08-25T10:00:01Z', 'openai', '{"model_name":"gpt-5"}'
        );
        """
    )
    connection.commit()
    connection.close()

    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "goose",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "goose.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion goose" in result.stdout
    assert "1 written" in result.stdout


def test_collects_aider(tmp_path: Path) -> None:
    home = tmp_path / "aider"
    home.mkdir()
    (home / "analytics.jsonl").write_text(
        '{"event":"launched","properties":{},"user_id":"synthetic",'
        '"time":1777300000}\n'
        '{"event":"exit","properties":{},"user_id":"synthetic",'
        '"time":1777300001}\n'
    )

    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "aider",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "aider.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion aider" in result.stdout
    assert "1 written" in result.stdout


def test_collects_amp(tmp_path: Path) -> None:
    home = tmp_path / "amp"
    path = home / "threads" / "T-cli.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"id":"T-cli","created":1787652000000,"messages":'
        '[{"role":"user","content":"synthetic"}]}',
        encoding="utf-8",
    )
    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "amp",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "amp.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion amp" in result.stdout
    assert "1 written" in result.stdout


def test_collects_claude_code(tmp_path: Path) -> None:
    home = tmp_path / "claude"
    path = home / "projects" / "project" / "session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"type":"user","sessionId":"session","uuid":"prompt",'
        '"timestamp":"2026-08-25T10:00:00Z",'
        '"message":{"role":"user","content":"synthetic"}}\n'
    )
    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "claude-code",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "claude.sqlite"),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "1 written" in result.stdout


def test_collects_opencode(tmp_path: Path) -> None:
    home = tmp_path / "opencode"
    home.mkdir()
    connection = sqlite3.connect(home / "opencode.db")
    connection.executescript(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL
        );
        CREATE TABLE session_message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            type TEXT NOT NULL,
            seq INTEGER NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        """
    )
    connection.execute("INSERT INTO session VALUES ('ses_cli', 1000, 2000)")
    connection.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("msg_cli", "ses_cli", "user", 1, 1000, 1000, json.dumps({"text": "x"})),
    )
    connection.commit()
    connection.close()

    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "opencode",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "opencode.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion opencode" in result.stdout
    assert "1 written" in result.stdout


def test_collects_pi(tmp_path: Path) -> None:
    home = tmp_path / "pi"
    path = home / "sessions" / "--project--" / "session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"type":"session","version":3,"id":"session-cli",'
        '"timestamp":"2026-08-25T10:00:00Z","cwd":"/project"}\n'
        '{"type":"message","id":"prompt","parentId":null,'
        '"timestamp":"2026-08-25T10:00:01Z",'
        '"message":{"role":"user","content":"synthetic"}}\n'
    )
    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "pi",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "pi.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion pi" in result.stdout
    assert "1 written" in result.stdout


def test_collects_gemini_cli(tmp_path: Path) -> None:
    home = tmp_path / "gemini"
    path = home / "tmp" / "project" / "chats" / "session-main.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"sessionId":"session","projectHash":"hash",'
        '"startTime":"2026-08-25T10:00:00Z"}\n'
        '{"id":"prompt","type":"user",'
        '"timestamp":"2026-08-25T10:00:01Z","content":"synthetic"}\n'
    )
    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "gemini",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "gemini.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion gemini" in result.stdout
    assert "1 written" in result.stdout


def test_collects_qwen_code(tmp_path: Path) -> None:
    home = tmp_path / "qwen"
    path = home / "projects" / "-project" / "chats" / "session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"uuid":"prompt","parentUuid":null,"sessionId":"session",'
        '"timestamp":"2026-08-26T10:00:00Z","type":"user",'
        '"cwd":"/project","version":"0.22.2",'
        '"message":{"role":"user","parts":[{"text":"synthetic"}]}}\n'
    )
    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "qwen",
            "--source",
            f"desktop={home}",
            "--database",
            str(tmp_path / "qwen.sqlite"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion qwen" in result.stdout
    assert "1 written" in result.stdout


def test_collects_all_detected_providers(tmp_path: Path, rollout_factory) -> None:
    codex_home = tmp_path / "codex"
    claude_home = tmp_path / "claude"
    continue_home = tmp_path / "continue"
    crush_home = tmp_path / "crush-project"
    kilo_home = tmp_path / "kilo"
    rollout_factory(codex_home)
    claude_path = claude_home / "projects" / "project" / "session.jsonl"
    claude_path.parent.mkdir(parents=True)
    claude_path.write_text(
        '{"type":"user","sessionId":"claude-session","uuid":"prompt",'
        '"timestamp":"2026-08-25T10:00:00Z",'
        '"message":{"role":"user","content":"synthetic"}}\n'
    )
    continue_path = continue_home / "sessions" / "session.json"
    continue_path.parent.mkdir(parents=True)
    continue_path.write_text(
        json.dumps(
            {
                "sessionId": "continue-session",
                "history": [{"message": {"role": "user", "content": "synthetic"}}],
            }
        ),
        encoding="utf-8",
    )
    kilo_home.mkdir()
    connection = sqlite3.connect(kilo_home / "kilo.db")
    connection.executescript(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL
        );
        CREATE TABLE message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        CREATE TABLE part (
            id TEXT PRIMARY KEY,
            message_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        INSERT INTO session VALUES ('kilo-session', 1000, 2000);
        """
    )
    connection.commit()
    connection.close()
    crush_data = crush_home / ".crush"
    crush_data.mkdir(parents=True)
    connection = sqlite3.connect(crush_data / "crush.db")
    connection.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, parent_session_id TEXT,
            prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        CREATE TABLE messages (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL,
            parts TEXT NOT NULL, model TEXT,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        INSERT INTO sessions VALUES ('crush-session', NULL, 0, 0, 1000, 2000);
        """
    )
    connection.commit()
    connection.close()
    database = tmp_path / "all.sqlite"

    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "all",
            "--source",
            f"desktop-codex={codex_home}",
            "--source",
            f"desktop-claude={claude_home}",
            "--source",
            f"desktop-continue={continue_home}",
            "--source",
            f"desktop-crush={crush_home}",
            "--source",
            f"desktop-kilo={kilo_home}",
            "--database",
            str(database),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Ingestion codex" in result.stdout
    assert "Ingestion claude" in result.stdout
    assert "Ingestion continue" in result.stdout
    assert "Ingestion crush" in result.stdout
    assert "Ingestion kilo" in result.stdout
    engine = create_database_engine(database)
    try:
        assert {row["provider"] for row in read_table(engine, "conversations")} == {
            "codex",
            "claude",
            "continue",
            "crush",
            "kilo",
        }
    finally:
        engine.dispose()

    empty = tmp_path / "empty"
    empty.mkdir()
    result = runner.invoke(
        app,
        ["collect", "--provider", "all", "--source", f"empty={empty}"],
    )
    assert result.exit_code == 2
    assert (
        "No supported provider data detected for source labels: empty" in result.output
    )


def test_collect_and_export(tmp_path: Path, rollout_factory) -> None:
    home = tmp_path / "codex"
    rollout_factory(home)
    database = tmp_path / "usage.sqlite"
    result = runner.invoke(
        app,
        [
            "collect",
            "--source",
            f"desktop={home}",
            "--database",
            str(database),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "1 written" in result.stdout

    reports = tmp_path / "reports"
    result = runner.invoke(
        app,
        ["export", "--database", str(database), "--output", str(reports)],
    )
    assert result.exit_code == 0, result.output
    assert (reports / "dashboard.html").is_file()
    assert [path.name for path in reports.iterdir()] == ["dashboard.html"]

    html = (reports / "dashboard.html").read_text(encoding="utf-8")
    assert '<div id="root"></div>' in html
    assert "offline_dashboard_root_missing" in html

    csv_reports = tmp_path / "csv-reports"
    result = runner.invoke(
        app,
        [
            "export",
            "--database",
            str(database),
            "--output",
            str(csv_reports),
            "--csv",
            "--no-dashboard",
        ],
    )
    assert result.exit_code == 0, result.output
    assert (csv_reports / "conversations.csv").is_file()
    assert not (csv_reports / "dashboard.html").exists()

    safe_reports = tmp_path / "safe-reports"
    result = runner.invoke(
        app,
        [
            "export",
            "--database",
            str(database),
            "--output",
            str(safe_reports),
            "--share-safe",
        ],
    )
    assert result.exit_code == 0, result.output
    assert [path.name for path in safe_reports.iterdir()] == ["dashboard.html"]
    assert "desktop" not in (safe_reports / "dashboard.html").read_text()

    (safe_reports / "detailed.csv").write_text("sensitive", encoding="utf-8")
    result = runner.invoke(
        app,
        [
            "export",
            "--database",
            str(database),
            "--output",
            str(safe_reports),
            "--share-safe",
        ],
    )
    assert result.exit_code == 2
    assert "must be empty" in result.output

    result = runner.invoke(
        app,
        [
            "export",
            "--database",
            str(database),
            "--share-safe",
            "--no-dashboard",
        ],
    )
    assert result.exit_code == 2
    assert "requires --dashboard" in normalized_cli_output(result.output)

    result = runner.invoke(
        app,
        ["export", "--database", str(database), "--share-safe", "--csv"],
    )
    assert result.exit_code == 2
    assert "cannot be combined" in normalized_cli_output(result.output)

    result = runner.invoke(
        app,
        ["export", "--database", str(database), "--no-dashboard"],
    )
    assert result.exit_code == 2
    assert "enable --dashboard or --csv" in normalized_cli_output(result.output)


def test_collect_and_export_machine_readable_results(
    tmp_path: Path, rollout_factory
) -> None:
    home = tmp_path / "codex"
    rollout = rollout_factory(home)
    database = tmp_path / "usage.sqlite"

    collected = runner.invoke(
        app,
        [
            "collect",
            "--source",
            f"desktop={home}",
            "--database",
            str(database),
            "--json",
        ],
    )
    assert collected.exit_code == 0, collected.output
    payload = json.loads(collected.stdout)
    assert payload["ingestions"][0] | {"run_id": "ignored"} == {
        "provider": "codex",
        "run_id": "ignored",
        "received": 1,
        "written": 1,
        "skipped": 0,
        "malformed": 0,
        "duplicates": 0,
    }

    reports = tmp_path / "reports"
    exported = runner.invoke(
        app,
        [
            "export",
            "--database",
            str(database),
            "--output",
            str(reports),
            "--json",
        ],
    )
    assert exported.exit_code == 0, exported.output
    assert json.loads(exported.stdout) == {
        "files": ["dashboard.html"],
        "written": 1,
    }

    with rollout.open("a", encoding="utf-8") as handle:
        handle.write("not-json\n")
    refused_database = tmp_path / "strict.sqlite"
    refused = runner.invoke(
        app,
        [
            "collect",
            "--source",
            f"desktop={home}",
            "--database",
            str(refused_database),
            "--strict",
        ],
    )
    assert refused.exit_code == 2
    assert "malformed provider" in normalized_cli_output(refused.output)
    assert not refused_database.exists()


def test_incremental_collect_batches_large_codex_store_and_is_restart_safe(
    tmp_path: Path,
    rollout_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "codex"
    rollout_factory(home, "conversation-b")
    rollout_factory(home, "conversation-a")
    database = tmp_path / "usage.sqlite"
    monkeypatch.setattr(
        "cli_consumption.adapters.codex.INCREMENTAL_CANDIDATES_PER_BATCH", 1
    )
    arguments = [
        "collect",
        "--incremental",
        "--source",
        f"desktop={home}",
        "--database",
        str(database),
        "--json",
    ]

    first = runner.invoke(app, arguments)
    second = runner.invoke(app, arguments)

    assert first.exit_code == second.exit_code == 0
    first_ingestion = json.loads(first.stdout)["ingestions"][0]
    second_ingestion = json.loads(second.stdout)["ingestions"][0]
    assert first_ingestion == {
        "provider": "codex",
        "batched": True,
        "batches": 2,
        "received": 2,
        "written": 2,
        "skipped": 0,
        "malformed": 0,
        "batch_duplicates": 0,
        "oversized": 0,
    }
    assert second_ingestion == first_ingestion | {"written": 0, "skipped": 2}
    assert json.loads(first.stdout)["incremental"] is True
    assert json.loads(first.stdout)["incremental_trigger"] == "requested"
    engine = create_database_engine(database)
    assert len(read_table(engine, "conversations")) == 2
    engine.dispose()


def test_incremental_strict_preflights_all_batches_before_creating_database(
    tmp_path: Path,
    rollout_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canary = "PROMPT_SECRET_CANARY"
    home = tmp_path / "codex"
    rollout_factory(home, "conversation-a")
    malformed = rollout_factory(home, "conversation-b")
    with malformed.open("a", encoding="utf-8") as handle:
        handle.write(canary + "\n")
    database = tmp_path / "strict.sqlite"
    monkeypatch.setattr(
        "cli_consumption.adapters.codex.INCREMENTAL_CANDIDATES_PER_BATCH", 1
    )

    result = runner.invoke(
        app,
        [
            "collect",
            "--incremental",
            "--strict",
            "--source",
            f"desktop={home}",
            "--database",
            str(database),
            "--json",
        ],
    )

    assert result.exit_code == 2
    assert json.loads(result.stdout) == {
        "error": {"code": "malformed_records", "provider": "codex"},
        "incremental": True,
        "incremental_trigger": "requested",
        "ingestions": [],
    }
    assert canary not in result.output
    assert not database.exists()


def test_incremental_strict_staging_has_a_cumulative_byte_limit(
    tmp_path: Path,
    rollout_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "codex"
    rollout_factory(home)
    database = tmp_path / "strict.sqlite"
    monkeypatch.setattr(_collection, "MAX_INCREMENTAL_STAGING_BYTES", 1)

    result = runner.invoke(
        app,
        [
            "collect",
            "--incremental",
            "--strict",
            "--source",
            f"desktop={home}",
            "--database",
            str(database),
            "--json",
        ],
    )

    assert result.exit_code == 2
    assert json.loads(result.stdout) == {
        "error": {"code": "provider_limit_exceeded", "provider": "codex"},
        "incremental": True,
        "incremental_trigger": "requested",
        "ingestions": [],
    }
    assert not database.exists()


@pytest.mark.parametrize("provider", ["aider", "grok"])
@pytest.mark.parametrize("all_providers", [False, True])
def test_collect_refuses_dangling_file_markers_and_keeps_other_sources(
    tmp_path: Path, provider: str, all_providers: bool
) -> None:
    good = tmp_path / "good"
    if provider == "aider":
        regular = analytics(good)
    else:
        regular = good / "sessions" / "workspace" / "session" / "summary.json"
        regular.parent.mkdir(parents=True)
        regular.write_bytes(b'{"info":{"id":"grok-1"}}')
    bad = tmp_path / "PRIVATE_PATH_CANARY"
    marker = bad / regular.relative_to(good)
    marker.parent.mkdir(parents=True)
    marker.symlink_to(tmp_path / "missing")
    # Inspecting another provider's nested marker must not abort detection.
    (good / ".crush").symlink_to(".crush", target_is_directory=True)
    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "all" if all_providers else provider,
            "--source",
            f"bad={bad}",
            "--source",
            f"good={good}",
            "--database",
            str(tmp_path / "usage.sqlite"),
            "--json",
        ],
    )
    assert result.exit_code == 0
    ingestion = next(
        row
        for row in json.loads(result.stdout)["ingestions"]
        if row["provider"] == provider
    )
    assert (ingestion["written"], ingestion["malformed"]) == (1, 1)
    assert "PRIVATE_PATH_CANARY" not in result.output


def test_incremental_late_oversized_line_is_skipped_and_counted_privately(
    tmp_path: Path,
    rollout_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "codex"
    rollout_factory(home, "conversation-a")
    target = home / "sessions" / "conversation-z-PRIVATE_PATH_CANARY.jsonl"
    target.write_bytes(b"x" * (MAX_PROVIDER_JSONL_LINE_BYTES + 1))
    database = tmp_path / "partial.sqlite"
    monkeypatch.setattr(
        "cli_consumption.adapters.codex.INCREMENTAL_CANDIDATES_PER_BATCH", 1
    )

    result = runner.invoke(
        app,
        [
            "collect",
            "--incremental",
            "--source",
            f"desktop={home}",
            "--database",
            str(database),
            "--json",
        ],
    )

    # A late file over the per-line limit is skipped alone; the batches before it
    # stay committed and the skip is reported only as a counter.
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert "error" not in payload
    assert payload["incremental"] is True
    assert payload["ingestions"][0]["batches"] == 2
    assert payload["ingestions"][0]["written"] == 1
    assert payload["ingestions"][0]["oversized"] == 1
    assert "PRIVATE_PATH_CANARY" not in result.output
    engine = create_database_engine(database)
    assert len(read_table(engine, "conversations")) == 1
    engine.dispose()


def test_collect_skips_an_inaccessible_parent_during_file_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "grok"
    sessions = home / "sessions" / "workspace"
    hidden = sessions / "PRIVATE_PATH_CANARY"
    visible = sessions / "visible"
    for session in (hidden, visible):
        session.mkdir(parents=True)
        (session / "summary.json").write_bytes(b'{"info":{"id":"grok-1"}}')

    original = Path.lstat

    def deny_hidden_file(path: Path):
        if path == hidden / "summary.json":
            raise PermissionError(f"Cannot search {hidden}")
        return original(path)

    monkeypatch.setattr(Path, "lstat", deny_hidden_file)
    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "all",
            "--source",
            f"machine={home}",
            "--database",
            str(tmp_path / "usage.sqlite"),
            "--json",
        ],
    )
    assert result.exit_code == 0
    grok = next(
        row
        for row in json.loads(result.stdout)["ingestions"]
        if row["provider"] == "grok"
    )
    assert (grok["written"], grok["malformed"]) == (1, 0)
    assert "PRIVATE_PATH_CANARY" not in result.output


def test_incremental_collection_preserves_existing_subagent_scope(
    tmp_path: Path, rollout_factory
) -> None:
    home = tmp_path / "codex"
    rollout = rollout_factory(home)
    spec = _collection.resolve_adapter_spec("codex")
    assert spec is not None
    original = spec.adapter_type().collect([("desktop", home)], [])
    original.subagents.append(
        {
            "id": "codex:desktop:child",
            "provider": "codex",
            "source_machine": "desktop",
            "parent_thread_id": "conversation-1",
            "child_thread_id": "child",
            "status": "completed",
            "created_at_ms": 1,
            "updated_at_ms": 2,
            "agent_role": "worker",
            "tokens_used": 3,
        }
    )
    database = tmp_path / "usage.sqlite"
    engine = create_database_engine(database)
    _collection.ingest_snapshot(engine, original)
    engine.dispose()
    rollout_factory(home, extra_event=True)
    arguments = [
        "collect",
        "--incremental",
        "--source",
        f"desktop={home}",
        "--database",
        str(database),
    ]

    without_state = runner.invoke(app, arguments)
    engine = create_database_engine(database)
    assert without_state.exit_code == 0, without_state.output
    assert len(read_table(engine, "subagents")) == 1
    engine.dispose()

    with closing(sqlite3.connect(home / "state_5.sqlite")) as connection:
        connection.executescript(
            """
            CREATE TABLE thread_spawn_edges (
                parent_thread_id, child_thread_id, status
            );
            CREATE TABLE threads (
                id, created_at_ms, updated_at_ms, agent_role, tokens_used
            );
            """
        )
    with rollout.open("a", encoding="utf-8") as handle:
        handle.write(
            '{"timestamp":"2026-08-25T10:00:06Z","type":"compacted","payload":{}}\n'
        )

    with_complete_state = runner.invoke(app, arguments)
    engine = create_database_engine(database)
    assert with_complete_state.exit_code == 0, with_complete_state.output
    assert len(read_table(engine, "subagents")) == 1
    engine.dispose()


def test_normal_collect_can_initialize_subagents_after_incremental_collect(
    tmp_path: Path, rollout_factory
) -> None:
    home = tmp_path / "codex"
    rollout_factory(home)
    with closing(sqlite3.connect(home / "state_5.sqlite")) as connection:
        connection.executescript(
            """
            CREATE TABLE thread_spawn_edges (
                parent_thread_id, child_thread_id, status
            );
            CREATE TABLE threads (
                id, created_at_ms, updated_at_ms, agent_role, tokens_used
            );
            INSERT INTO thread_spawn_edges VALUES ('parent', 'child', 'done');
            INSERT INTO threads VALUES ('child', 1, 2, 'worker', 3);
            """
        )
        connection.commit()
    database = tmp_path / "usage.sqlite"
    common = [
        "--source",
        f"desktop={home}",
        "--database",
        str(database),
    ]

    incremental = runner.invoke(app, ["collect", "--incremental", *common])
    normal = runner.invoke(app, ["collect", *common])

    assert incremental.exit_code == 0, incremental.output
    assert normal.exit_code == 0, normal.output
    engine = create_database_engine(database)
    assert len(read_table(engine, "subagents")) == 1
    engine.dispose()


def test_incremental_mode_rolls_over_candidate_budget_without_weakening_default(
    tmp_path: Path,
    rollout_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "codex"
    rollout_factory(home, "conversation-a")
    rollout_factory(home, "conversation-b")
    monkeypatch.setattr("cli_consumption.adapters._shared.MAX_PROVIDER_CANDIDATES", 1)
    monkeypatch.setattr(
        "cli_consumption.adapters.codex.INCREMENTAL_CANDIDATES_PER_BATCH", 1
    )
    common = ["--source", f"desktop={home}"]

    refused = runner.invoke(
        app,
        [
            "collect",
            "--no-incremental",
            *common,
            "--database",
            str(tmp_path / "default.sqlite"),
        ],
    )
    accepted = runner.invoke(
        app,
        [
            "collect",
            "--incremental",
            *common,
            "--database",
            str(tmp_path / "incremental.sqlite"),
        ],
    )

    assert refused.exit_code == 2
    assert "safety limits" in refused.stderr
    assert accepted.exit_code == 0, accepted.output


def test_export_accepts_bounded_dates_and_rejects_naive_timestamps(
    tmp_path: Path, rollout_factory
) -> None:
    home = tmp_path / "codex"
    rollout_factory(home)
    database = tmp_path / "usage.sqlite"
    collected = runner.invoke(
        app,
        [
            "collect",
            "--source",
            f"desktop={home}",
            "--database",
            str(database),
        ],
    )
    assert collected.exit_code == 0, collected.output

    reports = tmp_path / "bounded"
    result = runner.invoke(
        app,
        [
            "export",
            "--database",
            str(database),
            "--output",
            str(reports),
            "--since",
            "2026-08-25",
            "--until",
            "2026-08-25",
        ],
    )
    assert result.exit_code == 0, result.output
    html = (reports / "dashboard.html").read_text(encoding="utf-8")
    assert '"since":"2026-08-25T00:00:00.000000+00:00"' in html
    assert '"until":"2026-08-26T00:00:00.000000+00:00"' in html

    invalid = runner.invoke(
        app,
        [
            "export",
            "--database",
            str(database),
            "--since",
            "2026-08-25T10:00:00",
        ],
    )
    assert invalid.exit_code == 2
    assert "invalid export window" in normalized_cli_output(invalid.output)


LEGACY_METRICS_VALUE = "legacy-value"


def _capture_serve(monkeypatch, *, real_app: bool = False) -> dict[str, object]:
    class FakeEngine:
        def dispose(self) -> None: ...

    observed: dict[str, object] = {}

    def create(_engine, ingestion, **kwargs):
        observed.update(ingestion=ingestion, **kwargs)
        return "application"

    monkeypatch.delenv("CLI_CONSUMPTION_METRICS_TOKEN", raising=False)
    monkeypatch.delenv("CLI_CONSUMPTION_METRICS_CLIENTS", raising=False)
    monkeypatch.setattr(
        server_commands, "_open_database", lambda _database: FakeEngine()
    )
    if not real_app:
        monkeypatch.setattr("cli_consumption.api.create_app", create)
    monkeypatch.setattr("uvicorn.run", lambda *_args, **_kwargs: None)
    return observed


def test_serve_passes_labelled_metrics_clients(monkeypatch) -> None:
    observed = _capture_serve(monkeypatch)
    monkeypatch.setenv("CLI_CONSUMPTION_METRICS_TOKEN", LEGACY_METRICS_VALUE)
    monkeypatch.setenv("LAPTOP_METRICS", "laptop-value")
    monkeypatch.setenv("CI_METRICS", "ci-value")

    result = runner.invoke(
        app,
        [
            "serve",
            "--metrics-client",
            "laptop=LAPTOP_METRICS",
            "--metrics-client",
            "ci-runner=CI_METRICS",
        ],
    )

    assert result.exit_code == 0, result.output
    assert observed["metrics_token"] == LEGACY_METRICS_VALUE
    assert observed["metrics_clients"] == {
        "laptop": "laptop-value",
        "ci-runner": "ci-value",
    }


def test_serve_reads_metrics_clients_from_environment(monkeypatch) -> None:
    observed = _capture_serve(monkeypatch)
    monkeypatch.setenv("CLI_CONSUMPTION_METRICS_CLIENTS", "laptop=LAPTOP ci=CI_METRICS")
    monkeypatch.setenv("LAPTOP", "laptop-value")
    monkeypatch.setenv("CI_METRICS", "ci-value")

    result = runner.invoke(app, ["serve"])

    assert result.exit_code == 0, result.output
    assert observed["metrics_token"] is None
    assert observed["metrics_clients"] == {"laptop": "laptop-value", "ci": "ci-value"}


def test_serve_refuses_a_client_on_the_single_token_variable(monkeypatch) -> None:
    _capture_serve(monkeypatch)
    monkeypatch.setenv("CLI_CONSUMPTION_METRICS_TOKEN", "synthetic-canary-legacy")

    result = runner.invoke(
        app, ["serve", "--metrics-client", "laptop=CLI_CONSUMPTION_METRICS_TOKEN"]
    )

    assert result.exit_code == 2
    output = normalized_cli_output(result.output)
    assert "single metrics token" in output
    assert "synthetic-canary" not in output


def test_serve_single_metrics_token_is_unchanged(monkeypatch) -> None:
    observed = _capture_serve(monkeypatch)
    monkeypatch.setenv("CLI_CONSUMPTION_METRICS_TOKEN", LEGACY_METRICS_VALUE)

    result = runner.invoke(app, ["serve"])

    assert result.exit_code == 0, result.output
    assert observed["metrics_token"] == LEGACY_METRICS_VALUE
    assert observed["metrics_clients"] == {}


@pytest.mark.parametrize(
    "specs,expected",
    [
        (["laptop"], "LABEL=ENV_VAR"),
        (["Laptop=LAPTOP_METRICS"], "LABEL=ENV_VAR"),
        (["laptop=synthetic canary"], "LABEL=ENV_VAR"),
        (["laptop=UNSET_METRICS"], "unset or empty"),
        (["laptop=EMPTY_METRICS"], "unset or empty"),
        (["laptop=LAPTOP_METRICS", "laptop=CI_METRICS"], "repeats"),
        (["laptop=LAPTOP_METRICS", "ci=LAPTOP_METRICS"], "repeats"),
        (["laptop=LAPTOP_METRICS", "ci=SHARED_METRICS"], "reuses"),
        (["default=LAPTOP_METRICS"], "reserved"),
        (["synthetic-canary-read=UNSET_METRICS"], "differ from tokens"),
        (["synthetic-canary-ci=LAPTOP_METRICS", "x=CI_METRICS"], "differ from tokens"),
    ],
)
def test_serve_rejects_invalid_metrics_clients_without_secrets(
    monkeypatch, specs: list[str], expected: str
) -> None:
    _capture_serve(monkeypatch, real_app=True)
    monkeypatch.setenv("CLI_CONSUMPTION_METRICS_TOKEN", "synthetic-canary-legacy")
    monkeypatch.setenv("CLI_CONSUMPTION_READ_TOKEN", "synthetic-canary-read")
    monkeypatch.setenv("LAPTOP_METRICS", "synthetic-canary-laptop")
    monkeypatch.setenv("CI_METRICS", "synthetic-canary-ci")
    monkeypatch.setenv("SHARED_METRICS", "synthetic-canary-laptop")
    monkeypatch.setenv("EMPTY_METRICS", "")
    monkeypatch.delenv("UNSET_METRICS", raising=False)
    arguments = ["serve"]
    for spec in specs:
        arguments += ["--metrics-client", spec]

    result = runner.invoke(app, arguments)

    output = normalized_cli_output(result.output)
    assert result.exit_code == 2
    assert expected in output
    assert "synthetic-canary" not in output
    assert "synthetic canary" not in output
