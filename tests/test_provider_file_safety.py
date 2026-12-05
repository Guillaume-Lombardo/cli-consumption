from __future__ import annotations

import ast
import json
import os
import signal
import socket
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_aider_adapter import analytics
from test_amazon_q_adapter import _fixture as amazon_q_store
from test_amp_adapter import thread as amp_thread
from test_antigravity_adapter import _database as antigravity_database
from test_claude_adapter import transcript as claude_transcript
from test_cline_adapter import _fixture as cline_store
from test_continue_adapter import session as continue_session
from test_copilot_adapter import session as copilot_session
from test_crush_adapter import database as crush_database
from test_cursor_adapter import _meta_db as cursor_database
from test_cursor_adapter import _transcript as cursor_transcript
from test_gemini_adapter import session as gemini_session
from test_goose_adapter import database as goose_database
from test_grok_adapter import session as grok_session
from test_kilo_adapter import database as kilo_database
from test_kimi_adapter import _fixture as kimi_store
from test_mistral_vibe_adapter import session as mistral_session
from test_opencode_adapter import database as opencode_database
from test_openhands_adapter import conversation as openhands_conversation
from test_pi_adapter import session as pi_session
from test_plandex_adapter import _fixture as plandex_store
from test_qwen_adapter import session as qwen_session

from cli_consumption.adapters import _shared
from cli_consumption.adapters.base import Adapter, IncrementalAdapter
from cli_consumption.adapters.registry import ADAPTER_SPECS
from cli_consumption.models import Snapshot

PATH_CANARY = "private-path-canary"
CASES = (
    ("aider", analytics, ""),
    ("amazon-q", amazon_q_store, "data.sqlite3"),
    ("amp", amp_thread, ""),
    ("antigravity", antigravity_database, ""),
    ("claude", claude_transcript, ""),
    ("cline", cline_store, "sessions/sessions.db"),
    ("codex", None, ""),
    ("continue", continue_session, ""),
    ("copilot", copilot_session, ""),
    ("crush", crush_database, ""),
    ("cursor", cursor_transcript, ""),
    ("cursor", cursor_database, ""),
    ("gemini", gemini_session, ""),
    ("goose", goose_database, ""),
    ("grok", grok_session, "summary.json"),
    ("kilo", kilo_database, ""),
    ("kimi", kimi_store, "sessions/work-key/kimi-1/wire.jsonl"),
    ("mistral-vibe", mistral_session, "meta.json"),
    ("opencode", opencode_database, ""),
    ("openhands", openhands_conversation, "base_state.json"),
    ("pi", pi_session, ""),
    ("plandex", plandex_store, "orgs/org-1/plans/plan-1/conversation/u1.json"),
    ("qwen", qwen_session, ""),
)
ADAPTERS = {spec.name: spec.adapter_type for spec in ADAPTER_SPECS}
KINDS = (
    "fifo",
    "symlink",
    "broken-link",
    pytest.param(
        "device-link",
        marks=pytest.mark.skipif(
            not Path(os.devnull).is_char_device(), reason="requires a null device"
        ),
    ),
    "socket",
)

requires_posix = pytest.mark.skipif(
    not hasattr(os, "mkfifo"), reason="requires POSIX FIFOs and process alarms"
)


@contextmanager
def _deadline() -> Iterator[None]:
    def expired(signum, frame):
        pytest.fail("Provider collection blocked on a special file")

    former = signal.signal(signal.SIGALRM, expired)
    signal.alarm(5)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, former)


@contextmanager
def _special_file(path: Path, regular: Path, kind: str) -> Iterator[str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind in {"symlink", "device-link"}:
        path.symlink_to(regular if kind == "symlink" else os.devnull)
        yield "provider_file_symlink_not_allowed"
    elif kind == "broken-link":
        path.symlink_to(path.with_name("missing"))
        yield "provider_file_symlink_not_allowed"
    elif kind == "fifo":
        os.mkfifo(path)
        yield "provider_file_type_not_allowed"
    else:
        # Use a relative address so the system limit on UNIX socket paths is
        # independent of the test runner's temporary directory.
        with socket.socket(socket.AF_UNIX) as server:
            descriptor = os.open(".", os.O_RDONLY)
            try:
                os.chdir(path.parent)
                server.bind(path.name)
            finally:
                os.fchdir(descriptor)
                os.close(descriptor)
            yield "provider_file_type_not_allowed"


def _collect(
    adapter: Adapter, sources: list[tuple[str, Path]], incremental: bool
) -> list[Snapshot]:
    if incremental:
        assert isinstance(adapter, IncrementalAdapter)
        return [batch.snapshot for batch in adapter.collect_incrementally(sources, [])]
    return [adapter.collect(sources, [])]


def test_special_file_cases_cover_every_registered_adapter() -> None:
    assert {case[0] for case in CASES} == ADAPTERS.keys()


@pytest.mark.parametrize("kind", KINDS)
@requires_posix
@pytest.mark.parametrize(
    ("name", "build", "relative"),
    [pytest.param(*case, id=case[0]) for case in CASES],
)
def test_special_file_is_refused_and_regular_source_still_collects(
    name: str,
    build: Callable[[Path], Path | None] | None,
    relative: str,
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rollout_factory,
) -> None:
    good_home = tmp_path / "regular"
    bad_home = tmp_path / PATH_CANARY
    if build is None:
        good_path = rollout_factory(good_home)
    else:
        good_path = (build(good_home) or good_home) / relative
    bad_path = bad_home / good_path.relative_to(good_home)
    assert good_path.is_file()
    adapter = ADAPTERS[name]()
    opened = _shared._open_provider_descriptor
    refusals = []

    def record_refusal(path: Path, **kwargs) -> int:
        try:
            return opened(path, **kwargs)
        except _shared.ProviderFileTypeError as error:
            assert path == bad_path
            refusals.append(str(error))
            raise

    monkeypatch.setattr(_shared, "_open_provider_descriptor", record_refusal)
    with _special_file(bad_path, good_path, kind) as code:
        for incremental in (
            (False, True) if isinstance(adapter, IncrementalAdapter) else (False,)
        ):
            expected = _collect(adapter, [("good", good_home)], incremental)
            refusals.clear()
            with _deadline():
                observed = _collect(
                    adapter, [("bad", bad_home), ("good", good_home)], incremental
                )
            assert refusals and set(refusals) == {code}
            assert sum(s.malformed_records for s in observed) == (
                sum(s.malformed_records for s in expected) + 1
            )
            conversations = [row for s in expected for row in s.conversations]
            assert conversations
            assert [row for s in observed for row in s.conversations] == conversations
            assert PATH_CANARY not in json.dumps([s.to_dict() for s in observed])


def test_provider_raw_file_openers_are_confined_to_shared_helpers() -> None:
    root = Path(_shared.__file__).parent
    forbidden = {"open", "fdopen", "read_bytes", "read_text", "connect"}
    allowed = {
        "_open_provider_descriptor": {"os.open"},
        "_open_provider_file": {"os.fdopen"},
        "hold_provider_subdirectory": {"os.open"},
        "open_provider_sqlite": {"sqlite3.connect"},
    }
    violations = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_bytes(), filename=str(path))
        exemptions = {
            call.func
            for function in tree.body
            if path.name == "_shared.py"
            and isinstance(function, ast.FunctionDef)
            and function.name in allowed
            for call in ast.walk(function)
            if isinstance(call, ast.Call)
            and ast.unparse(call.func) in allowed[function.name]
        }
        for node in ast.walk(tree):
            if node in exemptions:
                continue
            if (
                (isinstance(node, ast.Name) and node.id in forbidden)
                or (isinstance(node, ast.Attribute) and node.attr in forbidden)
                or (
                    isinstance(node, ast.alias)
                    and node.name.rsplit(".", 1)[-1] in forbidden
                )
            ):
                violations.append(f"{path.name}:{node.lineno}")
    assert not violations, f"Use the shared provider file readers at {violations}"


def test_provider_session_directory_refuses_windows_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / PATH_CANARY
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda _path: SimpleNamespace(st_mode=stat.S_IFDIR, st_reparse_tag=0xA0000003),
    )
    with (
        pytest.raises(
            _shared.ProviderFileTypeError,
            match=r"^provider_directory_link_not_allowed$",
        ),
        _shared.hold_provider_subdirectory(directory),
    ):
        pytest.fail("A provider session junction was accepted")


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
@pytest.mark.parametrize("kind", ["fifo", "broken-link"])
@requires_posix
def test_sqlite_validates_paths_before_connecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str, kind: str
) -> None:
    db = tmp_path / "source.db"
    if suffix:
        db.write_bytes(b"regular")
    suspect = db.with_name(f"{db.name}{suffix}")
    if kind == "fifo":
        os.mkfifo(suspect)
        code = "provider_file_type_not_allowed"
    else:
        suspect.symlink_to(tmp_path / PATH_CANARY)
        code = "provider_file_symlink_not_allowed"

    def unexpected_connect(*args, **kwargs):
        pytest.fail("SQLite received a path before all files were validated")

    monkeypatch.setattr(_shared.sqlite3, "connect", unexpected_connect)
    budget = _shared.ProviderInputBudget()
    with (
        _deadline(),
        pytest.raises(_shared.ProviderFileTypeError, match=f"^{code}$"),
        _shared.open_provider_sqlite(db, budget),
    ):
        pytest.fail("The invalid SQLite input was accepted")
    assert budget.sqlite_file_bytes == 0


@pytest.mark.skipif(
    not Path(os.devnull).is_char_device(), reason="requires a null device"
)
@requires_posix
def test_a_character_device_is_rejected_directly() -> None:
    with (
        _deadline(),
        pytest.raises(
            _shared.ProviderFileTypeError, match=r"^provider_file_type_not_allowed$"
        ),
    ):
        _shared.read_bounded_bytes(Path(os.devnull))


def test_crush_registry_does_not_resolve_database_symlinks(tmp_path: Path) -> None:
    registry = tmp_path / "registry"
    registry.mkdir()
    target = crush_database(tmp_path / "real")
    alias = tmp_path / "alias"
    alias.mkdir()
    (alias / "crush.db").symlink_to(target)
    (registry / "projects.json").write_text(
        json.dumps(
            [
                {"path": "/first", "data_dir": str(alias)},
                {"path": "/second", "data_dir": str(target.parent)},
            ]
        ),
        encoding="utf-8",
    )

    snapshot = ADAPTERS["crush"]().collect([("test", registry)], [])
    assert snapshot.malformed_records == 1
    assert snapshot.duplicate_conversations == 0
    assert len(snapshot.conversations) == 1
