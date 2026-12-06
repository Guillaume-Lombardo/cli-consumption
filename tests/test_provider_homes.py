from __future__ import annotations

import json
import logging
import os
import platform
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from test_opencode_adapter import database as opencode_database
from typer.testing import CliRunner

from cli_consumption import cli
from cli_consumption.adapters._shared import ProviderSQLiteSourceError
from cli_consumption.adapters.mistral_vibe import MistralVibeSessionRootAdapter
from cli_consumption.adapters.opencode import OpenCodeDatabaseAdapter
from cli_consumption.adapters.openhands import OpenHandsConversationDirectoryAdapter
from cli_consumption.adapters.pi import PiSessionDirectoryAdapter
from cli_consumption.adapters.registry import (
    ADAPTER_SPECS,
    LocalSources,
    detect_local_sources,
    diagnose_provider,
    resolve_adapter_spec,
)
from cli_consumption.commands import _collection
from cli_consumption.models import Snapshot

CANARY = "PRIVATE_PROVIDER_HOME_CANARY"
PI_SESSION = "renamed.jsonl"
DIRECT_ADAPTERS = {
    "MISTRAL_VIBE_SESSION_ROOT": MistralVibeSessionRootAdapter,
    "OPENHANDS_CONVERSATIONS_DIR": OpenHandsConversationDirectoryAdapter,
    "PI_CODING_AGENT_SESSION_DIR": PiSessionDirectoryAdapter,
}
runner = CliRunner()

# Provider, variable, relative store under the override, marker under that store.
OVERRIDES = [
    ("amazon-q", "Q_CLI_DATA_DIR", "", "data.sqlite3"),
    *(
        [("amazon-q", "XDG_DATA_HOME", "amazon-q", "data.sqlite3")]
        if sys.platform.startswith("linux")
        else []
    ),
    *(
        [("amp", "XDG_DATA_HOME", "amp", "threads/thread.json")]
        if sys.platform not in {"darwin", "win32"}
        else []
    ),
    ("claude", "CLAUDE_CONFIG_DIR", "", "projects/project/session.jsonl"),
    (
        "antigravity",
        "ANTIGRAVITY_HOME",
        "",
        "conversations/00000000-0000-0000-0000-000000000001.db",
    ),
    ("claude", "XDG_CONFIG_HOME", "claude", "projects/project/session.jsonl"),
    ("cline", "CLINE_DATA_DIR", "", "sessions/sessions.db"),
    ("cline", "CLINE_DIR", "data", "sessions/sessions.db"),
    ("codex", "CODEX_HOME", "", "sessions/rollout-synthetic.jsonl"),
    ("continue", "CONTINUE_GLOBAL_DIR", "", "sessions/example.json"),
    ("copilot", "COPILOT_HOME", "", "session-state/session/events.jsonl"),
    ("crush", "CRUSH_GLOBAL_DATA", "", "projects.json"),
    ("crush", "XDG_DATA_HOME", "crush", "projects.json"),
    ("cursor", "CURSOR_CONFIG_DIR", "chats", "workspace/session/store.db"),
    ("cursor", "XDG_CONFIG_HOME", "cursor/chats", "workspace/session/store.db"),
    (
        "cursor",
        "CURSOR_DATA_DIR",
        "projects",
        "workspace/agent-transcripts/id/id.jsonl",
    ),
    ("gemini", "GEMINI_CLI_HOME", ".gemini", "tmp/project/chats/session.json"),
    ("goose", "GOOSE_PATH_ROOT", "data/sessions", "sessions.db"),
    ("goose", "XDG_DATA_HOME", "goose/sessions", "sessions.db"),
    ("grok", "GROK_HOME", "", "sessions/project/session/summary.json"),
    ("kilo", "XDG_DATA_HOME", "kilo", "kilo.db"),
    ("kimi", "KIMI_SHARE_DIR", "", "sessions/project/session/wire.jsonl"),
    ("kimi", "KIMI_CODE_HOME", "", "sessions/project/session_1/state.json"),
    ("mistral-vibe", "VIBE_HOME", "", "logs/session/session1/meta.json"),
    ("mistral-vibe", "MISTRAL_VIBE_SESSION_ROOT", "", "session1/meta.json"),
    ("opencode", "XDG_DATA_HOME", "opencode", "opencode.db"),
    ("openhands", "OPENHANDS_CONVERSATIONS_DIR", "", "id/base_state.json"),
    ("openhands", "OPENHANDS_PERSISTENCE_DIR", "", "conversations/id/base_state.json"),
    ("openhands", "OH_CONVERSATIONS_PATH", "", "id/base_state.json"),
    ("pi", "PI_CODING_AGENT_DIR", "", "sessions/--project--/session.jsonl"),
    ("pi", "PI_CODING_AGENT_SESSION_DIR", "", PI_SESSION),
    (
        "plandex",
        "PLANDEX_BASE_DIR",
        "",
        "orgs/org/plans/plan/conversation/message.json",
    ),
    ("qwen", "QWEN_HOME", "", "projects/project/chats/session.jsonl"),
    ("qwen", "QWEN_RUNTIME_DIR", "", "projects/project/chats/session.jsonl"),
]


@pytest.fixture
def local_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for _, variable, _, _ in OVERRIDES:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(platform, "node", lambda: "local-machine")
    return home


@pytest.mark.parametrize("absolute", [True, False])
def test_opencode_db_selects_one_file_and_explicit_source_wins(
    local_home: Path, monkeypatch: pytest.MonkeyPatch, absolute: bool
) -> None:
    data = local_home / "data"
    root = data / "opencode"
    stable = opencode_database(root)
    candidate = opencode_database(root / "custom").rename(
        root / "custom" / "usage.sqlite"
    )
    with closing(sqlite3.connect(candidate)) as connection, connection:
        connection.execute("DELETE FROM session_message")
    monkeypatch.setenv("XDG_DATA_HOME", str(data) if not absolute else CANARY)
    monkeypatch.setenv(
        "OPENCODE_DB", str(candidate if absolute else candidate.relative_to(root))
    )

    spec = resolve_adapter_spec("opencode")
    assert spec is not None
    sources = detect_local_sources(spec, for_collection=True)
    assert sources.paths == (candidate,)
    assert diagnose_provider(spec).status == "compatible"
    explicit = ["--source", f"machine={stable.parent}"]
    cases = (("opencode", [], 0), ("opencode", explicit, 178), ("all", explicit, 178))
    for index, (provider, source, expected) in enumerate(cases):
        destination = local_home / f"usage-{index}.sqlite"
        result = runner.invoke(
            cli.app,
            [
                "collect",
                "--provider",
                provider,
                "--database",
                str(destination),
                *source,
            ],
        )
        assert result.exit_code == 0, result.output
        with closing(sqlite3.connect(destination)) as connection:
            assert connection.execute(
                "SELECT total_tokens FROM conversations"
            ).fetchall() == [
                (expected,),
            ]


@pytest.mark.parametrize(
    "kind", ["empty", "memory", "missing", "directory", "corrupt", "symlink"]
)
def test_invalid_opencode_db_warns_without_disclosing_the_override(
    local_home: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    stable = opencode_database(local_home / ".local" / "share" / "opencode")
    candidate = local_home / CANARY
    value = str(candidate)
    if kind == "empty":
        value = " "
    elif kind == "memory":
        value = ":memory:"
    elif kind == "directory":
        candidate.mkdir()
    elif kind == "corrupt":
        candidate.write_text(CANARY)
    elif kind == "symlink":
        candidate.symlink_to(stable)
    monkeypatch.setenv("OPENCODE_DB", value)

    diagnostics = runner.invoke(cli.app, ["providers", "--json"])
    assert diagnostics.exit_code == 0
    opencode = next(
        row
        for row in json.loads(diagnostics.stdout)["providers"]
        if row["name"] == "opencode"
    )
    assert opencode["status"] == "degraded"
    assert opencode["warning"] == "provider_home_unavailable"
    collection = runner.invoke(
        cli.app,
        [
            "collect",
            "--provider",
            "opencode",
            "--database",
            str(local_home / "usage.sqlite"),
        ],
    )
    assert collection.exit_code != 0
    assert "opencode: provider_home_unavailable" in collection.stderr
    assert CANARY not in diagnostics.output + collection.output
    assert ":memory:" not in diagnostics.output + collection.output


def test_opencode_db_preserves_the_collection_limit_diagnostic(
    local_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = opencode_database(local_home / CANARY)
    monkeypatch.setenv("OPENCODE_DB", str(candidate))
    monkeypatch.setattr("cli_consumption.adapters._shared.MAX_PROVIDER_SQLITE_BYTES", 1)

    args = [
        "collect",
        "--provider",
        "opencode",
        "--database",
        str(local_home / "usage.sqlite"),
        "--json",
    ]
    for source in ([], ["--source", f"machine={candidate.parent}"]):
        result = runner.invoke(cli.app, [*args, *source])
        assert result.exit_code != 0
        assert json.loads(result.stdout)["error"] == {
            "code": "provider_limit_exceeded",
            "provider": "opencode",
        }
        assert CANARY not in result.output
        assert "provider_home_unavailable" not in result.output


@pytest.mark.parametrize(
    "error_code",
    [
        "provider_sqlite_source_changed",
        "provider_sqlite_wal_read_unavailable",
        "provider_sqlite_invalid_header",
    ],
)
def test_opencode_db_keeps_an_explicit_unreadable_source(
    local_home: Path, monkeypatch: pytest.MonkeyPatch, error_code: str
) -> None:
    candidate = opencode_database(local_home / CANARY)
    monkeypatch.setenv("OPENCODE_DB", str(candidate))

    if error_code == "provider_sqlite_invalid_header":
        wal = Path(f"{candidate}-wal")
        with closing(sqlite3.connect(candidate)) as writer:
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            writer.execute("CREATE TABLE wal_fixture (id INTEGER)")
            frames = wal.read_bytes()
        assert frames
        candidate.write_bytes(b"invalid SQLite header")
        wal.write_bytes(frames)
    else:

        def reject_read(path: Path) -> None:
            assert path == candidate
            raise ProviderSQLiteSourceError(error_code)

        monkeypatch.setattr(
            "cli_consumption.adapters.registry.validate_database_override", reject_read
        )
    spec = resolve_adapter_spec("opencode")
    assert spec is not None
    assert detect_local_sources(spec) == LocalSources(
        (candidate,), adapter_type=OpenCodeDatabaseAdapter
    )


def _touch(root: Path, marker: str) -> None:
    path = root / marker
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def _collect_snapshots(
    provider: str, sources: list[str] | None, projects: list[str] | None
) -> list[Snapshot]:
    """Collect every selected provider as one complete snapshot each."""
    plans, _ = _collection._plan_collection(provider, sources, projects, mode="never")
    snapshots = [plan.snapshot for plan in plans if plan.snapshot is not None]
    assert len(snapshots) == len(plans)
    return snapshots


def test_override_matrix_covers_the_registry() -> None:
    registered = {
        (spec.name, override.variable, override.suffix)
        for spec in ADAPTER_SPECS
        for override in (
            *spec.home_overrides,
            *(override for store in spec.local_homes for override in store.overrides),
        )
    }
    assert registered == {
        (provider, variable, suffix) for provider, variable, suffix, _ in OVERRIDES
    }


@pytest.mark.parametrize(("provider", "variable", "suffix", "marker"), OVERRIDES)
def test_override_selects_store_and_handles_empty_missing_and_symlink(
    local_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    variable: str,
    suffix: str,
    marker: str,
) -> None:
    spec = resolve_adapter_spec(provider)
    assert spec is not None
    if provider == "plandex":
        assert spec.default_home == "/plandex-server"
        spec = replace(spec, default_home=str(local_home / "plandex-server"))
    default_home = spec.default_home
    default_marker = marker
    if provider == "cursor":
        default_home = f".cursor/{Path(suffix).name}"
    if variable == "KIMI_CODE_HOME":
        default_home = ".kimi-code"
    if variable == "MISTRAL_VIBE_SESSION_ROOT":
        default_marker = f"logs/session/{marker}"
    if variable == "OPENHANDS_CONVERSATIONS_DIR":
        default_marker = f"conversations/{marker}"
    if variable == "OH_CONVERSATIONS_PATH":
        default_home = ".openhands/agent-canvas/conversations"
    if variable == "PI_CODING_AGENT_SESSION_DIR":
        default_marker = f"sessions/--project--/{marker}"
    default = local_home / default_home
    _touch(default, default_marker)
    assert detect_local_sources(spec, for_collection=True) == LocalSources((default,))

    monkeypatch.setenv(variable, " \t ")
    assert detect_local_sources(spec, for_collection=True) == LocalSources((default,))

    root = local_home / CANARY
    monkeypatch.setenv(variable, str(root))
    assert detect_local_sources(spec, for_collection=True) == LocalSources((), True)
    diagnostic = diagnose_provider(spec).to_dict()
    assert diagnostic["status"] == "degraded"
    assert diagnostic["warning"] == "provider_home_unavailable"
    assert CANARY not in json.dumps(diagnostic)

    relocated = root / suffix
    _touch(relocated, marker)
    expected = LocalSources((relocated,), adapter_type=DIRECT_ADAPTERS.get(variable))
    assert detect_local_sources(spec, for_collection=True) == expected
    assert "warning" not in diagnose_provider(spec).to_dict()

    link = local_home / "directory-link"
    link.symlink_to(root, target_is_directory=True)
    monkeypatch.setenv(variable, str(link))
    assert detect_local_sources(spec, for_collection=True) == expected


@pytest.mark.parametrize(
    ("provider", "preferred", "alternate"),
    [
        ("amazon-q", "Q_CLI_DATA_DIR", "XDG_DATA_HOME"),
        ("claude", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME"),
        ("cline", "CLINE_DATA_DIR", "CLINE_DIR"),
        ("crush", "CRUSH_GLOBAL_DATA", "XDG_DATA_HOME"),
        ("cursor", "CURSOR_CONFIG_DIR", "XDG_CONFIG_HOME"),
        ("goose", "GOOSE_PATH_ROOT", "XDG_DATA_HOME"),
        ("openhands", "OPENHANDS_CONVERSATIONS_DIR", "OPENHANDS_PERSISTENCE_DIR"),
        ("pi", "PI_CODING_AGENT_SESSION_DIR", "PI_CODING_AGENT_DIR"),
        ("qwen", "QWEN_RUNTIME_DIR", "QWEN_HOME"),
    ],
)
def test_precedence_between_overrides(
    local_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    preferred: str,
    alternate: str,
) -> None:
    spec = resolve_adapter_spec(provider)
    assert spec is not None
    if (provider, alternate) not in {(row[0], row[1]) for row in OVERRIDES}:
        pytest.skip("This platform has no alternate override for this provider")
    paths = []
    for name, variable, suffix, marker in OVERRIDES:
        if name == provider and variable in {preferred, alternate}:
            root = local_home / variable
            _touch(root / suffix, marker)
            monkeypatch.setenv(variable, str(root))
            if variable == preferred:
                paths.append(root / suffix)
    assert detect_local_sources(spec, for_collection=True) == LocalSources(
        tuple(paths), adapter_type=DIRECT_ADAPTERS.get(preferred)
    )
    monkeypatch.setenv(preferred, str(local_home / CANARY))
    assert detect_local_sources(spec, for_collection=True) == LocalSources((), True)


def test_claude_combines_default_and_comma_separated_homes(
    local_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = resolve_adapter_spec("claude")
    assert spec is not None
    config, legacy = (local_home / path for path in (".config/claude", ".claude"))
    for root in (config, legacy):
        _touch(root, "projects/project/session.jsonl")
    assert detect_local_sources(spec).paths == (config, legacy)

    xdg_root = local_home / "xdg"
    _touch(xdg_root / "claude", "projects/project/session.jsonl")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_root))
    assert detect_local_sources(spec).paths == (xdg_root / "claude", legacy)

    first, second = local_home / "primary", local_home / "secondary"
    for root in (first, second):
        _touch(root, "projects/project/session.jsonl")
    monkeypatch.setenv(
        "CLAUDE_CONFIG_DIR", f" ~/primary, {second}, {first}, , ~{CANARY}"
    )
    assert detect_local_sources(spec) == LocalSources((first, second), True)


def test_kimi_keeps_both_generations_with_independent_overrides(
    local_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = resolve_adapter_spec("kimi")
    assert spec is not None
    legacy, modern = local_home / "legacy", local_home / "modern"
    _touch(legacy, "sessions/project/session/wire.jsonl")
    _touch(modern, "sessions/project/session_1/state.json")
    monkeypatch.setenv("KIMI_SHARE_DIR", str(legacy))
    monkeypatch.setenv("KIMI_CODE_HOME", str(modern))
    assert detect_local_sources(spec).paths == (legacy, modern)
    monkeypatch.setenv("KIMI_CODE_HOME", f"~{CANARY}")
    assert detect_local_sources(spec) == LocalSources((legacy,), True)


@pytest.mark.parametrize(
    "kind", ["unexpandable", "relative", "loop", "file", "permission", "missing"]
)
def test_unavailable_home_reports_private_warning_and_other_providers_collect(
    local_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    rollout_factory,
    kind: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    codex = local_home / f"{CANARY}-valid"
    rollout_factory(codex)
    monkeypatch.setenv("CODEX_HOME", str(codex))
    invalid = local_home / f"{CANARY}-invalid"
    value = str(invalid)
    if kind == "unexpandable":
        value = f"~{CANARY}"
    elif kind == "relative":
        value = f"{CANARY}/relative"
    elif kind == "loop":
        invalid.symlink_to(invalid)
    elif kind == "file":
        invalid.touch()
    elif kind == "permission":
        invalid.mkdir()
        original_access = os.access
        monkeypatch.setattr(
            "cli_consumption.adapters.registry.os.access",
            lambda path, mode: path != invalid and original_access(path, mode),
        )
    monkeypatch.setenv("KIMI_CODE_HOME", value)
    database = tmp_path / "usage.sqlite"

    for command in (
        ["providers"],
        ["collect", "--provider", "all", "--database", str(database)],
        ["quick", "--database", str(database)],
    ):
        for flags in ([], ["--json"]):
            result = runner.invoke(cli.app, [*command, *flags])
            assert result.exit_code == 0, result.output
            assert CANARY not in result.output
            assert "Traceback" not in result.output
            assert "provider_home_unavailable" in result.output
            assert "kimi" in result.output
            if flags:
                payload = json.loads(result.stdout)
                if command[0] == "providers":
                    providers = {item["name"]: item for item in payload["providers"]}
                    assert providers["kimi"]["warning"] == "provider_home_unavailable"
                    assert providers["codex"]["status"] == "compatible"
                else:
                    ingestions = payload.get("collection", payload)["ingestions"]
                    assert [item["provider"] for item in ingestions] == ["codex"]
                    assert "kimi: provider_home_unavailable" in result.stderr

    result = runner.invoke(cli.app, ["collect", "--provider", "kimi", "--json"])
    assert result.exit_code == 2, result.output
    assert "provider_home_unavailable" in result.stderr
    assert CANARY not in result.output
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT id FROM conversations").fetchall() == [
            ("codex:conversation-1",)
        ]
        assert CANARY not in "\n".join(db.iterdump())
    assert CANARY.encode() not in database.read_bytes()
    assert CANARY not in caplog.text


def test_explicit_source_overrides_invalid_environment_and_moved_id_is_stable(
    local_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rollout_factory,
) -> None:
    default = local_home / ".codex"
    rollout_factory(default)
    database = tmp_path / "usage.sqlite"
    args = ["collect", "--provider", "codex", "--database", str(database), "--json"]

    def collect(*extra: str) -> dict:
        result = runner.invoke(cli.app, [*args, *extra])
        assert result.exit_code == 0, result.output
        assert CANARY not in result.output
        assert result.stderr == ""
        return json.loads(result.stdout)["ingestions"][0]

    assert collect()["written"] == 1
    moved = default.rename(tmp_path / f"{CANARY}-moved=codex")
    assert not default.exists()
    monkeypatch.setenv("CODEX_HOME", str(moved))
    assert collect()["skipped"] == 1
    monkeypatch.setenv("CODEX_HOME", f"~{CANARY}")
    assert collect("--source", f"local-machine={moved}")["skipped"] == 1
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT id FROM conversations").fetchall() == [
            ("codex:conversation-1",)
        ]
        assert CANARY not in "\n".join(db.iterdump())


def test_cursor_pairs_metadata_and_transcripts_from_split_homes(
    local_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_cursor_adapter import SESSION_ID, _meta_db, _transcript

    config = local_home / f"{CANARY}-config"
    data = local_home / f"{CANARY}-data"
    _meta_db(config)
    _transcript(data)
    monkeypatch.setenv("CURSOR_CONFIG_DIR", str(config))
    monkeypatch.setenv("CURSOR_DATA_DIR", str(data))
    (snapshot,) = _collect_snapshots("cursor", None, None)
    (conversation,) = snapshot.conversations
    assert conversation["id"] == f"cursor:{SESSION_ID}"
    assert conversation["iterations"] == 2
    assert conversation["models"] == ["claude-4-sonnet"]
    assert snapshot.duplicate_conversations == 0
    assert CANARY not in json.dumps(snapshot.to_dict())


def test_claude_counts_an_xdg_directory_alias_once(
    local_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_incremental_collection import _claude_sessions

    legacy = _claude_sessions(local_home / ".claude", 1)
    xdg_root = local_home / "xdg"
    xdg_root.mkdir()
    alias = xdg_root / "claude"
    alias.symlink_to(legacy, target_is_directory=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_root))
    spec = resolve_adapter_spec("claude")
    assert spec is not None
    assert detect_local_sources(spec).paths == (alias,)
    (snapshot,) = _collect_snapshots("claude", None, None)
    assert len(snapshot.conversations) == 1
    assert snapshot.duplicate_conversations == 0


@pytest.mark.parametrize("provider", ["openhands", "pi"])
@pytest.mark.parametrize("nested_has_sessions", [False, True])
def test_direct_session_stores_ignore_nested_legacy_layout(
    local_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    nested_has_sessions: bool,
) -> None:
    from test_openhands_adapter import conversation
    from test_pi_adapter import session

    source = local_home / CANARY
    if provider == "openhands":
        direct = conversation(local_home)
        source.mkdir()
        direct.rename(source / direct.name)
        variable = "OPENHANDS_CONVERSATIONS_DIR"
        expected_id = f"openhands:{direct.name}"
        if nested_has_sessions:
            nested = conversation(source)
            state = nested / "base_state.json"
            state.write_text(state.read_text().replace(direct.name, "nested-id"))
        else:
            (source / "conversations").mkdir()
    else:
        direct = session(local_home)
        source.mkdir()
        direct.rename(source / PI_SESSION)
        variable = "PI_CODING_AGENT_SESSION_DIR"
        expected_id = "pi:session-1"
        if nested_has_sessions:
            nested = session(source)
            nested.write_text(nested.read_text().replace("session-1", "nested-id"))
        else:
            (source / "sessions").mkdir()
    monkeypatch.setenv(variable, str(source))

    # Diagnosis and both collection modes must choose the same layout.
    spec = resolve_adapter_spec(provider)
    assert spec is not None
    assert diagnose_provider(spec).status == "compatible"
    (snapshot,) = _collect_snapshots(provider, None, None)
    assert [row["id"] for row in snapshot.conversations] == [expected_id]
    assert CANARY not in json.dumps(snapshot.to_dict())
    database = local_home / "usage.sqlite"
    result = runner.invoke(
        cli.app,
        [
            "collect",
            "--provider",
            provider,
            "--incremental",
            "--database",
            str(database),
        ],
    )
    assert result.exit_code == 0, result.output
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT id FROM conversations").fetchall() == [(expected_id,)]

    if nested_has_sessions:
        (explicit,) = _collect_snapshots(provider, [f"local-machine={source}"], None)
        assert [row["id"] for row in explicit.conversations] == [
            f"{provider}:nested-id"
        ]


@pytest.mark.parametrize(
    ("store", "status", "malformed"),
    [
        ("foreign-only", "no-data", 0),
        ("valid", "compatible", 0),
        ("damaged", "degraded", 1),
    ],
)
def test_pi_discovers_only_workspace_journals(
    local_home: Path, rollout_factory, store: str, status: str, malformed: int
) -> None:
    from test_pi_adapter import session

    codex = rollout_factory(local_home / ".codex")
    pi = local_home / ".pi" / "agent"
    foreign = pi / "sessions" / "2026" / "08" / "25" / codex.name
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(codex.read_bytes())
    # Even a Pi-shaped record deep inside an unrelated tree is out of scope.
    foreign.with_name("forged.jsonl").write_text(
        json.dumps({"type": "session", "id": CANARY}) + "\n"
    )
    (pi / "sessions" / "--linked--").symlink_to(
        foreign.parent, target_is_directory=True
    )
    if store != "foreign-only":
        journal = session(pi)
        if store == "damaged":
            # A real journal with a malformed header is still diagnosable.
            journal.with_name("2026-08-25T10-00-00.000Z_damaged.jsonl").write_text(
                json.dumps({"type": "session", "id": [CANARY]}) + "\n"
            )

    providers = runner.invoke(cli.app, ["providers", "--json"])
    assert providers.exit_code == 0, providers.output
    diagnostic = next(
        row for row in json.loads(providers.stdout)["providers"] if row["name"] == "pi"
    )
    assert diagnostic["status"] == status
    assert diagnostic["issues"] == (["malformed-records"] if malformed else [])
    assert CANARY not in providers.output

    for mode in ("--no-incremental", "--incremental"):
        result = runner.invoke(
            cli.app,
            [
                "collect",
                "--provider",
                "all",
                mode,
                "--database",
                str(local_home / f"{mode}.sqlite"),
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        rows = {row["provider"]: row for row in json.loads(result.stdout)["ingestions"]}
        assert rows["codex"]["written"] == 1
        if store == "foreign-only":
            assert "pi" not in rows
        else:
            assert (rows["pi"]["written"], rows["pi"]["malformed"]) == (1, malformed)
        assert CANARY not in result.output


def test_collect_all_with_explicit_sources_uses_only_their_store_layouts(
    local_home: Path, rollout_factory
) -> None:
    from test_claude_adapter import transcript
    from test_pi_adapter import session

    session(local_home / ".pi" / "agent")
    codex = local_home / "codex-copy"
    claude = local_home / "claude-copy"
    rollout_factory(codex)
    transcript(claude)
    (claude / "sessions").mkdir()

    snapshots = _collect_snapshots("all", [f"codex={codex}", f"claude={claude}"], None)
    selected = {
        snapshot.provider: (len(snapshot.conversations), snapshot.malformed_records)
        for snapshot in snapshots
    }
    assert selected["codex"] == selected["claude"] == (1, 0)
    assert "pi" not in selected


def test_openhands_direct_store_ignores_unrelated_inaccessible_directory(
    local_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_openhands_adapter import conversation

    from cli_consumption.adapters import _shared, openhands

    path = conversation(local_home)
    source = path.parent
    unrelated = source / "unrelated"
    unrelated.mkdir()
    original = _shared.provider_file_present

    def inaccessible(candidate: Path) -> bool:
        if candidate.parent == unrelated:
            raise PermissionError
        return original(candidate)

    monkeypatch.setattr(_shared, "provider_file_present", inaccessible)
    monkeypatch.setattr(openhands, "provider_file_present", inaccessible)
    monkeypatch.setenv("OPENHANDS_CONVERSATIONS_DIR", str(source))

    database = local_home / "usage.sqlite"
    result = runner.invoke(
        cli.app,
        ["collect", "--provider", "openhands", "--database", str(database), "--json"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["ingestions"][0]["written"] == 1


@pytest.mark.parametrize("override", ["absolute", "empty", "relative", "symlink"])
def test_cursor_xdg_config_and_default_data_are_independent(
    local_home: Path, monkeypatch: pytest.MonkeyPatch, override: str
) -> None:
    from test_cursor_adapter import SESSION_ID, _meta_db, _transcript

    xdg = local_home / "xdg"
    legacy = local_home / ".cursor"
    config = xdg / "cursor"
    metadata = _meta_db(config)
    # A store leaf can also contain directories whose names look like root markers.
    (config / "chats" / "projects").mkdir()
    _transcript(legacy)
    _meta_db(legacy, lastUsedModel="legacy-model")
    if override == "empty":
        value = ""
    elif override == "relative":
        value = CANARY
    elif override == "symlink":
        alias = local_home / "alias"
        alias.symlink_to(xdg, target_is_directory=True)
        value = str(alias)
    else:
        value = str(xdg)
    monkeypatch.setenv("XDG_CONFIG_HOME", value)

    spec = resolve_adapter_spec("cursor")
    assert spec is not None
    local = detect_local_sources(spec, for_collection=True)
    assert local.home_unavailable is (override == "relative")
    expected = [legacy / "projects"]
    if override != "relative":
        expected.insert(
            0, legacy / "chats" if override == "empty" else metadata.parents[2]
        )
    assert local.paths == tuple(expected)

    (snapshot,) = _collect_snapshots("cursor", None, None)
    (conversation,) = snapshot.conversations
    assert conversation["id"] == f"cursor:{SESSION_ID}"
    assert conversation["iterations"] == 2
    assert conversation["normalization_version"] == 2
    expected_models = {
        "empty": ["legacy-model"],
        "relative": [],
    }
    assert conversation["models"] == expected_models.get(override, ["claude-4-sonnet"])
    assert snapshot.duplicate_conversations == 0
    assert CANARY not in json.dumps(snapshot.to_dict())
