from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import subprocess
import time
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import inspect, select, text
from starlette.testclient import TestClient
from storage_helpers import postgresql_engine
from test_snapshot_files import _keys
from typer.testing import CliRunner

from cli_consumption import git_activity
from cli_consumption.adapters.codex import infer_project
from cli_consumption.api import create_app
from cli_consumption.cli import app
from cli_consumption.commands import _collection, transfer
from cli_consumption.git_activity import (
    GitActivityError,
    GitActivitySettings,
    collect_git_activity,
    commit_fingerprint,
    git_activity_snapshots,
    join_commits,
    repository_label,
    settings_from_options,
)
from cli_consumption.git_report import (
    CORRELATION_NOTICE,
    aggregate_git_activity,
    render_git_report,
)
from cli_consumption.models import Snapshot, SnapshotValidationError
from cli_consumption.reporting import ReportFilters
from cli_consumption.retention import retain_before
from cli_consumption.schema import downgrade_database, verify_current_database_schema
from cli_consumption.snapshot_extraction import extract_snapshots
from cli_consumption.snapshot_files import read_snapshot_file, write_snapshot_file
from cli_consumption.snapshot_split import encoded_size, split_partial_snapshot
from cli_consumption.storage import (
    GitCommit,
    create_database_engine,
    ingest_snapshot,
    initialize_database,
)
from cli_consumption.sync import request_size, snapshot_idempotency_key
from cli_consumption.usage_report import UsageQuery

GIT = shutil.which("git") or "git"
CANARY = "GIT_PRIVATE_CANARY_G1L661"
OWN_EMAIL = "me@example.com"
OTHER_EMAIL = "other@example.com"
NOW = datetime(2026, 8, 26, tzinfo=UTC)
KEY = b"k" * 32
ORIGIN = f"https://alice:{CANARY}@git.example/acme/service.git?token={CANARY}"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A user home whose global config only defines the local user.email."""
    directory = tmp_path / "home"
    directory.mkdir()
    (directory / ".gitconfig").write_text(f"[user]\n\temail = {OWN_EMAIL}\n")
    monkeypatch.setenv("HOME", str(directory))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(directory / ".config"))
    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    return directory


def _git(
    repo: Path,
    *arguments: str,
    date: str = "2026-08-25T10:15:00Z",
    email: str = OWN_EMAIL,
    stdin: bytes | None = None,
) -> bytes:
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(repo.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Dev",
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": "Dev",
        "GIT_COMMITTER_EMAIL": email,
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
    }
    completed = subprocess.run(  # noqa: S603 - test fixture with fixed git argv
        [
            GIT,
            "-c",
            "init.defaultBranch=main",
            "-c",
            "commit.gpgsign=false",
            *arguments,
        ],
        cwd=repo,
        env=environment,
        input=stdin,
        capture_output=True,
        check=True,
    )
    return completed.stdout


def _commit(
    repo: Path,
    files: dict[str, bytes],
    *,
    date: str,
    email: str = OWN_EMAIL,
    message: str = "change",
) -> str:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        _git(repo, "add", "--", name)
    _git(repo, "commit", "-q", "-m", message, date=date, email=email)
    return _git(repo, "rev-parse", "HEAD").decode().strip()


def _repository(root: Path, origin: str | None = ORIGIN) -> tuple[Path, list[str]]:
    """Build a repository; returns it and the object ids of own in-window commits."""
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    if origin is not None:
        _git(root, "remote", "add", "origin", origin)
    # Outside the 30-day window ending at NOW.
    _commit(root, {"old.txt": b"old\n"}, date="2026-07-01T00:00:00Z")
    own = [
        _commit(
            root,
            {"a.txt": b"1\n2\n3\n", "b.bin": b"\0binary\0"},
            date="2026-08-25T10:15:00Z",
        ),
        _commit(root, {"a.txt": b"1\nX\n3\n4\n"}, date="2026-08-25T11:40:00Z"),
    ]
    _commit(
        root,
        {"c.txt": b"1\n2\n3\n4\n5\n"},
        date="2026-08-25T12:00:00Z",
        email=OTHER_EMAIL,
    )
    _git(root, "checkout", "-q", "-b", "topic")
    own.append(_commit(root, {"d.txt": b"d\n"}, date="2026-08-25T13:05:00Z"))
    _git(root, "checkout", "-q", "main")
    _git(
        root, "merge", "-q", "--no-ff", "-m", "merge", "topic", date="2026-08-25T14:00Z"
    )
    return root, own


def _settings(*paths: Path, **overrides: Any) -> GitActivitySettings:
    return GitActivitySettings(repositories=tuple(paths), **overrides)


def _collect(*paths: Path, mappings=None, **overrides: Any):
    return collect_git_activity(_settings(*paths, **overrides), mappings or [], now=NOW)


def _record(**overrides: Any) -> dict[str, Any]:
    return {
        "project": "service",
        "fingerprint": commit_fingerprint("a" * 40),
        "committed_at": "2026-08-25T10:00:00.000000+00:00",
        "additions": 3,
        "deletions": 1,
        "files_changed": 2,
        "author_identity": None,
        **overrides,
    }


def _rows(engine) -> list[dict[str, Any]]:
    table = GitCommit.__table__
    with engine.connect() as connection:
        query = select(table).order_by(table.c.project, table.c.fingerprint)
        return [dict(row) for row in connection.execute(query).mappings()]


def _assert_private(*values: object) -> None:
    for value in values:
        serialized = value if isinstance(value, str) else json.dumps(value, default=str)
        assert CANARY not in serialized
        assert OWN_EMAIL not in serialized
        assert OTHER_EMAIL not in serialized
        assert "alice" not in serialized
        assert "a.txt" not in serialized


def _script(path: Path, marker: Path) -> Path:
    path.write_text(f'#!/bin/sh\necho ran >> "{marker}"\ncat\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


# Collection


def test_synthetic_repository_counts_own_commits(tmp_path: Path, home: Path) -> None:
    repo, own = _repository(tmp_path / "service")
    result = _collect(repo)

    assert result.summary() == {
        "repositories": 1,
        "commits": 3,
        "skipped": {},
        "truncated": False,
    }
    by_fingerprint = {row["fingerprint"]: row for row in result.commits}
    assert set(by_fingerprint) == {commit_fingerprint(oid) for oid in own}
    first, second, topic = (by_fingerprint[commit_fingerprint(oid)] for oid in own)
    assert first == {
        "project": "service",
        "fingerprint": commit_fingerprint(own[0]),
        "committed_at": "2026-08-25T10:00:00.000000+00:00",
        "additions": 3,
        "deletions": 0,
        "files_changed": 2,  # the binary file counts without lines
        "author_identity": None,
    }
    assert (second["additions"], second["deletions"], second["files_changed"]) == (
        2,
        1,
        1,
    )
    assert second["committed_at"] == "2026-08-25T11:00:00.000000+00:00"
    assert topic["additions"] == 1
    assert all(len(row["fingerprint"]) == 32 for row in result.commits)
    assert all(oid not in json.dumps(result.commits) for oid in own)
    assert all(oid[:12] not in json.dumps(result.commits) for oid in own)
    _assert_private(result.commits, result.summary())

    everyone = _collect(repo, authors="all")
    assert len(everyone.commits) == 4
    assert {row["author_identity"] for row in everyone.commits} == {None}


def test_disabled_settings_never_run_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        git_activity.subprocess, "Popen", lambda *_, **__: pytest.fail("ran git")
    )
    result = collect_git_activity(GitActivitySettings(), [("x", str(tmp_path))])
    assert result.summary()["repositories"] == 0
    assert not result.commits


def test_project_mapping_labels_repositories(tmp_path: Path, home: Path) -> None:
    repo, _ = _repository(tmp_path / "work" / "service", origin=None)
    mappings = [("mapped-name", str(tmp_path / "work"))]

    # Without an origin, a repository needs a --project label.
    assert _collect(repo).skipped == {"git_origin_unavailable": 1}
    assert {row["project"] for row in _collect(repo, mappings=mappings).commits} == {
        "mapped-name"
    }
    exact = [("exact", str(repo))]
    included = collect_git_activity(
        GitActivitySettings(include_mappings=True), exact, now=NOW
    )
    assert {row["project"] for row in included.commits} == {"exact"}
    # A mapping prefix that is not itself a root is skipped, not searched.
    parent = collect_git_activity(
        GitActivitySettings(include_mappings=True), mappings, now=NOW
    )
    assert parent.skipped == {"git_repository_unavailable": 1} or parent.skipped == {
        "git_not_repository_root": 1
    }
    assert not parent.commits


def test_adversarial_names_messages_and_refs_never_leak(
    tmp_path: Path, home: Path
) -> None:
    repo = tmp_path / "service"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", ORIGIN)
    _commit(repo, {"base.txt": b"x\n"}, date="2026-08-25T09:00:00Z")
    _git(repo, "checkout", "-q", "-b", f"{CANARY}-branch")
    names = {
        f"{CANARY}\nline\twith tab => x.txt": b"1\n",
        "{a => b}.txt": b"1\n",
        "-\t-\tfake.txt": b"1\n",
        f"\x1e{'0' * 40}\x1f1\x1fevil@example.com": b"1\n",
        f"{CANARY}.bin": b"\0",
    }
    message = (
        f"{CANARY}\n\x1e{'f' * 40}\x1f1\x1f{OWN_EMAIL}\n999\t999\tfake\n"
        f"Signed-off-by: {CANARY}"
    )
    tricky = _commit(repo, names, date="2026-08-25T10:30:00Z", message=message)
    _git(repo, "mv", "base.txt", f"{CANARY}-renamed.txt")
    _git(repo, "commit", "-q", "-m", CANARY, date="2026-08-25T10:45:00Z")
    _git(repo, "tag", f"{CANARY}-tag")

    result = _collect(repo)

    rows = {row["fingerprint"]: row for row in result.commits}
    assert len(rows) == 3
    row = rows[commit_fingerprint(tricky)]
    assert (row["additions"], row["deletions"], row["files_changed"]) == (4, 0, 5)
    renamed = [
        value
        for key, value in rows.items()
        if key not in {commit_fingerprint(tricky)} and value["deletions"]
    ]
    # A rename counts as a deletion and an addition: --no-renames.
    assert [(r["additions"], r["deletions"], r["files_changed"]) for r in renamed] == [
        (1, 1, 2)
    ]
    _assert_private(result.commits, result.summary())
    assert "fake" not in json.dumps(result.commits)
    assert "evil" not in json.dumps(result.commits)


def test_numstat_parser_handles_chunking_and_malformed_tokens() -> None:
    oid = b"a" * 40
    other = b"b" * 40
    stream = (
        b"\x1e" + oid + b"\x1f1756116000\x1fMe@Example.com\0"
        b"\n2\t1\tname\0"
        b"-\t-\tbinary\0"
        b"1\t0\t\0old\0new\0"  # rename form: both paths are skipped
        b"\x1e" + other + b"\x1f1756116000\x1fme@example.com\0"
        b"\nnot-a-number\t1\tpath\0"
        b"\x1e" + b"zz" * 20 + b"\x1f1\x1fme@example.com\0"
        b"1\t1\tignored\0"
    )
    for size in (1, 7, len(stream)):
        state = git_activity._StreamState()
        parsed = []
        for start in range(0, len(stream), size):
            parsed.extend(state.feed(stream[start : start + size]))
        parsed.extend(state.finish())
        assert [(c.object_id, c.additions, c.deletions, c.files) for c in parsed] == [
            (oid, 3, 1, 3)
        ]
        assert parsed[0].email == b"me@example.com"
        assert state.headers == 3


def test_hooks_malicious_config_and_environment_never_execute(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _repository(tmp_path / "service")
    marker = tmp_path / "marker"
    script = _script(tmp_path / "evil.sh", marker)
    # Sign HEAD with a fake signature so log.showSignature would call gpg.
    head = _git(repo, "cat-file", "commit", "HEAD")
    header, body = head.split(b"\n\n", 1)
    signature = b"gpgsig -----BEGIN PGP SIGNATURE-----\n \n -----END PGP SIGNATURE-----"
    signed = _git(
        repo,
        "hash-object",
        "-t",
        "commit",
        "-w",
        "--stdin",
        stdin=header + b"\n" + signature + b"\n\n" + body,
    ).strip()
    _git(repo, "update-ref", "refs/heads/main", signed.decode())
    hooks = repo / ".git" / "hooks"
    for hook in (
        "post-checkout",
        "pre-commit",
        "post-index-change",
        "reference-transaction",
    ):
        _script(hooks / hook, marker)
    (repo / ".gitattributes").write_text("* diff=evil\n")
    include = tmp_path / "included.gitconfig"
    include.write_text(f"[core]\n\tpager = {script}\n")
    for key, value in (
        ("core.fsmonitor", str(script)),
        ("core.pager", str(script)),
        ("core.hooksPath", str(hooks)),
        ("core.sshCommand", str(script)),
        ("diff.external", str(script)),
        ("diff.evil.textconv", str(script)),
        ("diff.evil.command", str(script)),
        ("log.showSignature", "true"),
        ("gpg.program", str(script)),
        ("gpg.openpgp.program", str(script)),
        ("pager.log", str(script)),
        ("pager.config", str(script)),
        ("include.path", str(include)),
        ("diff.renames", "copies"),
        ("log.follow", "true"),
        ("core.quotePath", "false"),
    ):
        _git(repo, "config", key, value)
    (home / ".gitconfig").write_text(
        f"[user]\n\temail = {OWN_EMAIL}\n[core]\n\tpager = {script}\n"
        f"\tfsmonitor = {script}\n[diff]\n\texternal = {script}\n"
    )
    trace = tmp_path / "trace.log"
    for name, value in (
        ("GIT_EXTERNAL_DIFF", str(script)),
        ("GIT_PAGER", str(script)),
        ("PAGER", str(script)),
        ("GIT_SSH_COMMAND", str(script)),
        ("GIT_CONFIG_PARAMETERS", f"'core.pager'='{script}'"),
        ("GIT_CONFIG_COUNT", "1"),
        ("GIT_CONFIG_KEY_0", "diff.external"),
        ("GIT_CONFIG_VALUE_0", str(script)),
        ("GIT_TRACE", str(trace)),
        ("GIT_TRACE2_EVENT", str(trace)),
        ("GIT_DIR", str(tmp_path / "elsewhere")),
        ("GIT_WORK_TREE", str(tmp_path)),
        ("GIT_NAMESPACE", CANARY),
    ):
        monkeypatch.setenv(name, value)

    assert not marker.exists()  # the fixture itself ran no hook
    result = _collect(repo)

    assert not marker.exists()
    assert not trace.exists()
    assert result.skipped == {}
    assert len(result.commits) == 3
    assert {row["additions"] for row in result.commits} >= {3, 2, 1}
    _assert_private(result.commits)


def test_untrusted_and_unusable_repositories_are_skipped(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _repository(tmp_path / "service")
    (repo / "nested").mkdir()
    plain = tmp_path / "plain"
    plain.mkdir()
    file = tmp_path / "file"
    file.write_text("x")

    assert _collect(repo / "nested").skipped == {"git_not_repository_root": 1}
    assert _collect(plain).skipped == {"git_not_repository_root": 1}
    assert _collect(tmp_path / "missing").skipped == {"git_repository_unavailable": 1}
    assert _collect(file).skipped == {"git_repository_unavailable": 1}

    real = os.getuid()
    monkeypatch.setattr(git_activity.os, "getuid", lambda: real + 1)
    untrusted = _collect(repo)
    assert untrusted.skipped == {"git_repository_untrusted": 1}
    assert not untrusted.commits
    monkeypatch.setattr(git_activity.os, "getuid", lambda: real)

    # Git's own safe.directory refusal is a skip, never a widened trust.
    monkeypatch.setattr(git_activity, "_run_git", lambda *_, **__: None)
    assert _collect(repo).skipped == {"git_repository_refused": 1}


def _marker_absent_after(repo: Path, marker: Path, mappings=None, **overrides: Any):
    result = _collect(repo, mappings=mappings, **overrides)
    assert not marker.exists()
    return result


def test_partial_clone_never_fetches_from_a_configured_remote(
    tmp_path: Path, home: Path
) -> None:
    source, _ = _repository(tmp_path / "source")
    _git(source, "config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "service"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--no-checkout",
        "--filter=blob:none",
        f"file://{source}",
        str(clone),
    )
    marker = tmp_path / "marker"
    script = _script(tmp_path / "upload-pack.sh", marker)
    _git(clone, "config", "remote.origin.uploadpack", str(script))
    _git(clone, "config", "protocol.file.allow", "always")
    _git(clone, "config", "core.sshCommand", str(script))
    _git(clone, "config", "remote.origin.url", f"ext::{script} %S")
    _git(clone, "config", "protocol.ext.allow", "always")

    result = _marker_absent_after(clone, marker, mappings=[("service", str(clone))])
    # Missing blobs cannot be fetched, so the log fails closed.
    assert result.skipped == {"git_log_failed": 1}
    assert not result.commits


def test_relative_path_entries_never_resolve_inside_the_repository(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _repository(tmp_path / "service")
    marker = tmp_path / "marker"
    _script(repo / "git", marker)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PATH", f".{os.pathsep}bin{os.pathsep}{os.environ['PATH']}")
    assert "." not in git_activity._absolute_path().split(os.pathsep)
    # With no absolute entry left, the current directory is never searched.
    with monkeypatch.context() as local:
        local.setenv("PATH", f".{os.pathsep}bin")
        assert git_activity._find_git() is None
    result = _marker_absent_after(repo, marker)
    assert len(result.commits) == 3


def test_repository_config_cannot_claim_the_user_email(
    tmp_path: Path, home: Path
) -> None:
    repo, own = _repository(tmp_path / "service")
    _git(repo, "config", "user.email", OTHER_EMAIL)
    result = _collect(repo)
    assert {row["fingerprint"] for row in result.commits} == {
        commit_fingerprint(oid) for oid in own
    }
    # includeIf in the user's own configuration still selects a per-repo email.
    (home / "work.gitconfig").write_text(f"[user]\n\temail = {OTHER_EMAIL}\n")
    (home / ".gitconfig").write_text(
        f"[user]\n\temail = {OWN_EMAIL}\n"
        f'[includeIf "gitdir:{repo}/"]\n\tpath = {home / "work.gitconfig"}\n'
    )
    assert len(_collect(repo).commits) == 1
    # Each repository resolves its own email, whatever the collection order.
    plain, plain_own = _repository(tmp_path / "plain")
    for order in ((repo, plain), (plain, repo)):
        collected = _collect(*order, mappings=[("plain", str(plain))])
        by_project = {}
        for row in collected.commits:
            by_project.setdefault(row["project"], set()).add(row["fingerprint"])
        assert by_project["plain"] == {commit_fingerprint(oid) for oid in plain_own}
        assert len(by_project["service"]) == 1


def test_git_file_targets_must_be_owned(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _repository(tmp_path / "service")
    worktree = tmp_path / "worktree"
    _git(repo, "worktree", "add", "-q", str(worktree), "topic")
    checked: list[Path] = []
    original = git_activity._require_owned

    def record(path: Path) -> None:
        checked.append(path.resolve())
        original(path)

    monkeypatch.setattr(git_activity, "_require_owned", record)
    assert len(_collect(worktree).commits) == 3
    assert (repo / ".git").resolve() in checked
    assert (repo / ".git" / "worktrees" / "worktree").resolve() in checked

    real = os.getuid()
    target = (repo / ".git").resolve()
    monkeypatch.setattr(
        git_activity.os,
        "getuid",
        lambda: real + 1 if checked and checked[-1] == target else real,
    )
    checked.clear()
    assert _collect(worktree).skipped == {"git_repository_untrusted": 1}


def test_submodule_pointers_and_future_dates(tmp_path: Path, home: Path) -> None:
    repo, _ = _repository(tmp_path / "service")
    _commit(
        repo,
        {".gitmodules": b'[submodule "lib"]\n\tpath = vendor/lib\n\tignore = all\n'},
        date="2026-08-25T14:30:00Z",
    )
    _git(
        repo,
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{'1' * 40},vendor/lib",
    )
    _git(repo, "commit", "-q", "-m", "bump", date="2026-08-25T15:00:00Z")
    _commit(repo, {"future.txt": b"x\n"}, date="2026-09-30T00:00:00Z")
    result = _collect(repo)
    assert len(result.commits) == 5  # the forged future commit is dropped
    bump = [
        row for row in result.commits if row["committed_at"].startswith("2026-08-25T15")
    ]
    assert [(row["files_changed"], row["additions"]) for row in bump] == [(1, 1)]


def test_missing_git_and_missing_email_are_reported(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _repository(tmp_path / "service")
    (home / ".gitconfig").write_text("")
    assert _collect(repo).skipped == {"git_author_email_unavailable": 1}
    # Every author needs no local email.
    assert len(_collect(repo, authors="all").commits) == 4
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert _collect(repo).skipped == {"git_unavailable": 1}


def test_identity_modes(tmp_path: Path, home: Path) -> None:
    repo, _ = _repository(tmp_path / "service")
    raw = _collect(repo, identity="raw")
    assert {row["author_identity"] for row in raw.commits} == {f"raw:{OWN_EMAIL}"}
    hashed = _collect(repo, identity="hmac", identity_key=KEY)
    identities = {row["author_identity"] for row in hashed.commits}
    assert len(identities) == 1
    [identity] = identities
    assert re.fullmatch(r"hmac-sha256:[0-9a-f]{64}", identity)
    other = _collect(repo, identity="hmac", identity_key=b"z" * 32)
    assert {row["author_identity"] for row in other.commits} != identities
    _assert_private(hashed.commits)
    everyone = _collect(repo, identity="hmac", identity_key=KEY, authors="all")
    assert len({row["author_identity"] for row in everyone.commits}) == 2

    # A printable author id without "@" keeps a pseudonym but never a raw identity.
    hmac_settings = _settings(identity="hmac", identity_key=KEY)
    assert git_activity._identity(b"builder", hmac_settings)
    assert git_activity._identity(b"builder", _settings(identity="raw")) is None
    with pytest.raises(GitActivityError, match="git_identity_key_missing"):
        GitActivitySettings(identity="hmac", identity_key=b"short")
    with pytest.raises(GitActivityError, match="git_window_invalid"):
        GitActivitySettings(days=367)


def test_settings_read_the_identity_key_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(git_activity.IDENTITY_KEY_ENV, raising=False)
    with pytest.raises(GitActivityError, match="git_identity_key_missing"):
        settings_from_options(
            ["x"], include_mappings=False, days=30, authors="mine", identity="hmac"
        )
    monkeypatch.setenv(git_activity.IDENTITY_KEY_ENV, "k" * 32)
    settings = settings_from_options(
        ["x"], include_mappings=False, days=30, authors="mine", identity="hmac"
    )
    assert settings.identity_key == KEY
    assert "k" * 32 not in repr(settings)
    with pytest.raises(GitActivityError, match="git_authors_invalid"):
        settings_from_options(
            None, include_mappings=True, days=30, authors="x", identity="off"
        )


@pytest.mark.parametrize(
    ("url", "label"),
    [
        ("https://github.com/acme/demo-app.git", "demo-app"),
        ("git@github.com:acme/demo-app.git", "demo-app"),
        ("ssh://git.example/acme/service.git", "service"),
        ("https://git.example/acme/service/", "service"),
        ("/srv/git/service.git", "service"),
        ("demo", "demo"),
    ],
)
def test_repository_label_matches_codex_git_labels(url: str, label: str) -> None:
    assert repository_label(url) == label
    assert infer_project({"git": {"repository_url": url}}, []) == (label, "git")


@pytest.mark.parametrize(
    ("url", "label"),
    [
        (ORIGIN, "service"),
        (f"https://{CANARY}@host/acme/x.git#frag", "x"),
        ("", None),
        ("https://host/", None),
        ("https://host/acme/..", None),
        ("https://host/acme/.git", None),
        ("https://host/acme/-option", None),
        (f"https://host/acme/{'a' * 300}", None),
        ("https://host/acme/name\nother", None),
        ("https://host/acme/na me", None),
        ("C:\\repos\\service.git", "service"),
    ],
)
def test_repository_label_drops_credentials_and_rejects_unsafe(
    url: str, label: str | None
) -> None:
    assert repository_label(url) == label


# Bounds


def _huge_repository(root: Path, commits: int, name: str = "huge") -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "remote", "add", "origin", f"https://git.example/acme/{name}.git")
    stamp = int(datetime(2026, 8, 25, tzinfo=UTC).timestamp())
    lines = []
    for index in range(commits):
        content = f"{index}\n".encode()
        lines += [
            b"commit refs/heads/main",
            f"committer Dev <{OWN_EMAIL}> {stamp + index} +0000".encode(),
            b"data 1",
            b"m",
            f"M 100644 inline f{index}.txt".encode(),
            f"data {len(content)}".encode(),
            content,
        ]
    _git(root, "fast-import", "--quiet", stdin=b"\n".join(lines) + b"\n")
    return root


def test_huge_history_is_bounded_and_marked(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _huge_repository(tmp_path / "huge", 300)
    complete = _collect(repo)
    assert len(complete.commits) == 300
    assert not complete.truncated

    monkeypatch.setattr(git_activity, "MAX_COMMITS_PER_REPOSITORY", 25)
    bounded = _collect(repo)
    assert len(bounded.commits) == 25
    assert bounded.truncated

    monkeypatch.setattr(git_activity, "MAX_COMMITS_PER_REPOSITORY", 10_000)
    monkeypatch.setattr(git_activity, "MAX_LOG_COMMITS", 40)
    # Git's own bound applies before the author filter and is reported too.
    assert _collect(repo, authors="all").truncated

    monkeypatch.setattr(git_activity, "MAX_LOG_COMMITS", 40_000)
    monkeypatch.setattr(git_activity, "MAX_LOG_BYTES", 2_000)
    by_bytes = _collect(repo)
    assert by_bytes.truncated
    assert 0 < len(by_bytes.commits) < 300

    monkeypatch.setattr(git_activity, "MAX_LOG_BYTES", 64 * 1024 * 1024)
    second = _huge_repository(tmp_path / "second", 30, "second")
    monkeypatch.setattr(git_activity, "MAX_COMMITS", 310)
    total = _collect(repo, second)
    assert len(total.commits) == 310
    assert total.truncated
    monkeypatch.setattr(git_activity, "MAX_REPOSITORIES", 1)
    first_only = _collect(repo, second)
    assert first_only.repositories == 1
    assert first_only.truncated


def _fake_git(tmp_path: Path, body: str) -> str:
    path = tmp_path / "fake-git"
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def test_stream_runner_enforces_timeout_bytes_and_failure(tmp_path: Path) -> None:
    received: list[bytes] = []

    def keep(chunk: bytes) -> bool:
        received.append(chunk)
        return True

    started = time.monotonic()
    outcome = git_activity._stream_git(
        _fake_git(tmp_path, "exec sleep 30"), tmp_path, [], keep, timeout=0.3
    )
    assert outcome == "stopped"
    assert time.monotonic() - started < 10

    flood = _fake_git(tmp_path, "while :; do echo xxxxxxxxxxxxxxxxxxxx; done")
    assert git_activity._stream_git(flood, tmp_path, [], keep, limit=10_000) == (
        "stopped"
    )
    assert git_activity._stream_git(flood, tmp_path, [], lambda _: False) == "stopped"
    # A first read larger than the bound still delivers the prefix within it.
    received.clear()
    assert git_activity._stream_git(flood, tmp_path, [], keep, limit=10) == "stopped"
    assert b"".join(received) == b"xxxxxxxxxx"
    assert (
        git_activity._stream_git(_fake_git(tmp_path, "exit 3"), tmp_path, [], keep)
        == "failed"
    )
    assert (
        git_activity._stream_git(str(tmp_path / "absent"), tmp_path, [], keep)
        == "failed"
    )
    echo = _fake_git(tmp_path, 'printf "%s|" "$@"; env')
    received.clear()
    assert git_activity._stream_git(echo, tmp_path, ["log"], keep) == "complete"
    output = b"".join(received).decode()
    assert "core.hooksPath=" in output
    assert "GIT_CONFIG_NOSYSTEM=1" in output
    assert f"GIT_CONFIG_GLOBAL={os.devnull}" in output
    assert "GIT_TERMINAL_PROMPT=0" in output


def test_short_query_rejects_oversized_output(tmp_path: Path) -> None:
    flood = _fake_git(tmp_path, "printf '%0100d' 0")
    assert (
        git_activity._run_git(flood, tmp_path, ["config"], timeout=5, limit=50) is None
    )
    assert git_activity._run_git(flood, tmp_path, ["config"], timeout=5, limit=500)


# Deduplication, idempotency, and storage


def test_two_clones_count_once_and_ingestion_is_idempotent(
    tmp_path: Path, home: Path
) -> None:
    repo, own = _repository(tmp_path / "service")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--no-local", str(repo), str(clone))
    _git(clone, "remote", "set-url", "origin", "git@git.example:acme/service.git")

    result = _collect(repo, clone)
    assert result.repositories == 2
    assert len(result.commits) == 3
    # The same root given twice is read once.
    assert _collect(repo, repo).repositories == 1

    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        for clone_result in (_collect(clone), _collect(repo), result):
            for snapshot in git_activity_snapshots("codex", clone_result.commits):
                for _ in range(2):
                    ingest_snapshot(
                        engine,
                        snapshot,
                        idempotency_key=snapshot_idempotency_key(snapshot),
                    )
                ingest_snapshot(engine, snapshot)
        rows = _rows(engine)
        assert len(rows) == 3
        assert {row["fingerprint"] for row in rows} == {
            commit_fingerprint(oid) for oid in own
        }
        assert sum(row["additions"] for row in rows) == 6
    finally:
        engine.dispose()


def test_merge_is_order_independent(tmp_path: Path) -> None:
    first = _record(additions=5, author_identity=f"raw:{'b' * 5}@x.io")
    second = _record(
        committed_at="2026-08-25T09:00:00.000000+00:00",
        deletions=7,
        files_changed=1,
        author_identity=None,
    )
    third = _record(author_identity=f"raw:{'a' * 5}@x.io")
    expected = join_commits(join_commits(first, second), third)
    assert expected == join_commits(third, join_commits(second, first))
    assert expected == {
        **first,
        "committed_at": "2026-08-25T09:00:00.000000+00:00",
        "deletions": 7,
        "files_changed": 2,
        "author_identity": f"raw:{'a' * 5}@x.io",
    }
    outcomes = []
    for name, order in (("a", (first, second, third)), ("b", (third, second, first))):
        engine = create_database_engine(tmp_path / f"{name}.sqlite")
        try:
            for record in order:
                ingest_snapshot(
                    engine,
                    Snapshot(provider="codex", git_commits=[record], partial=True),
                )
            outcomes.append(_rows(engine))
        finally:
            engine.dispose()
    assert outcomes[0] == outcomes[1] == [expected]


@pytest.mark.parametrize("backend", ["sqlite", "unversioned-sqlite", "postgresql"])
def test_git_migration_converges_from_0012(tmp_path: Path, backend: str) -> None:
    records = [
        _record(fingerprint=commit_fingerprint(f"{index:040x}"), additions=index)
        for index in range(1_200)
    ]
    snapshots = git_activity_snapshots("codex", records)
    fresh = create_database_engine(tmp_path / "fresh.sqlite")
    sqlite = create_database_engine(tmp_path / "upgrade.sqlite")
    target = postgresql_engine() if backend == "postgresql" else nullcontext(sqlite)
    try:
        for snapshot in snapshots:
            ingest_snapshot(fresh, snapshot)
        with target as upgraded:
            initialize_database(upgraded)
            downgrade_database(upgraded, "0012")
            assert "git_commits" not in inspect(upgraded).get_table_names()
            if backend == "unversioned-sqlite":
                with upgraded.begin() as connection:
                    connection.execute(text("DROP TABLE alembic_version"))
            initialize_database(upgraded)
            with upgraded.connect() as connection:
                verify_current_database_schema(connection)
                assert (
                    connection.scalar(text("SELECT version_num FROM alembic_version"))
                    == "0018"
                )
            for snapshot in reversed(snapshots):
                ingest_snapshot(upgraded, snapshot)
                ingest_snapshot(upgraded, snapshot)
            assert _rows(upgraded) == _rows(fresh)
            downgrade_database(upgraded, "0012")
            initialize_database(upgraded)
            assert not _rows(upgraded)
    finally:
        sqlite.dispose()
        fresh.dispose()


def test_postgresql_merge_uses_binary_text_order() -> None:
    with postgresql_engine() as engine:
        initialize_database(engine)
        identities = ["raw:Zed@x.io", "raw:abc@x.io", None]
        for identity in identities:
            ingest_snapshot(
                engine,
                Snapshot(
                    provider="codex",
                    git_commits=[_record(author_identity=identity)],
                    partial=True,
                ),
            )
        [row] = _rows(engine)
        assert row["author_identity"] == "raw:Zed@x.io"


# Snapshot contract and transport


@pytest.mark.parametrize(
    "invalid",
    [
        {"fingerprint": "a" * 31},
        {"fingerprint": "A" * 32},
        {"fingerprint": "a" * 64},
        {"committed_at": "2026-08-25T10:15:00Z"},
        {"committed_at": "2026-08-25T10:00:00+05:30"},
        {"committed_at": CANARY},
        {"additions": -1},
        {"additions": 1_000_000_001},
        {"additions": True},
        {"deletions": "1"},
        {"files_changed": 10_000_001},
        {"author_identity": CANARY},
        {"author_identity": "hmac-sha256:" + "0" * 63},
        {"author_identity": "raw:a b"},
        {"author_identity": "raw:no-at-sign"},
        {"author_identity": "raw:a@b@c"},
        {"project": f"{CANARY}\nx"},
        {"project": ""},
        {"path": CANARY},
        {"message": CANARY},
    ],
)
def test_invalid_commit_records_are_rejected(invalid: dict[str, Any]) -> None:
    payload = Snapshot(provider="codex", partial=True).to_dict()
    payload["git_commits"] = [_record(**invalid)]
    with pytest.raises(SnapshotValidationError) as error:
        Snapshot.from_dict(payload)
    assert CANARY not in str(error.value)


def test_schema_7_contract_for_git_commits(tmp_path: Path) -> None:
    snapshot = Snapshot(provider="codex", git_commits=[_record()], partial=True)
    payload = snapshot.to_dict()
    assert payload["schema_version"] == 8
    assert Snapshot.from_dict(payload).git_commits == [_record()]
    # Empty collections are omitted, keeping older shapes unchanged.
    assert "git_commits" not in Snapshot(provider="codex").to_dict()
    for version in (5, 6):
        with pytest.raises(SnapshotValidationError):
            Snapshot.from_dict({**payload, "schema_version": version})
    complete = {**payload, "partial": False}
    duplicated = {**payload, "git_commits": [_record(), _record(additions=9)]}
    # Rejected by the strict model itself, so signed files are refused on reading.
    for candidate in (complete, duplicated):
        with pytest.raises(SnapshotValidationError):
            Snapshot.from_dict(candidate)
    engine = create_database_engine(tmp_path / "usage.sqlite")
    initialize_database(engine)
    try:
        with pytest.raises(SnapshotValidationError):
            ingest_snapshot(engine, Snapshot(provider="codex", git_commits=[_record()]))
        assert not _rows(engine)
    finally:
        engine.dispose()


def test_split_charges_the_optional_collection_key() -> None:
    records = [
        _record(fingerprint=commit_fingerprint(f"{index:040x}")) for index in range(3)
    ]
    snapshot = Snapshot(provider="codex", git_commits=records, partial=True)
    single = Snapshot(provider="codex", git_commits=records[:1], partial=True)
    limit = encoded_size(single.to_dict())
    pieces = split_partial_snapshot(snapshot, limit)
    assert [len(piece.git_commits) for piece in pieces] == [1, 1, 1]
    assert all(encoded_size(piece.to_dict()) <= limit for piece in pieces)


def test_sync_and_upload_split_git_snapshots_to_the_request_bound() -> None:
    records = [
        _record(fingerprint=commit_fingerprint(f"{index:040x}")) for index in range(4)
    ]
    other = Snapshot(provider="codex")
    git = Snapshot(provider="codex", git_commits=records, partial=True)

    class Client:
        max_request_bytes = (
            request_size(
                Snapshot(
                    provider="codex", git_commits=records[:2], partial=True
                ).to_dict()
            )
            + 64
        )

    parts = transfer._bounded_git_parts([other, git], Client())
    assert parts[0] is other
    assert 2 <= len(parts[1:]) < 4
    assert sum(len(part.git_commits) for part in parts[1:]) == 4
    assert all(
        request_size(part.to_dict()) <= Client.max_request_bytes for part in parts
    )
    assert transfer._bounded_git_parts([other], object()) == [other]


def test_split_signed_files_extraction_and_retention(tmp_path: Path) -> None:
    records = [
        _record(fingerprint=commit_fingerprint(f"{index:040x}"), additions=index)
        for index in range(40)
    ]
    records.append(
        _record(
            fingerprint=commit_fingerprint("f" * 40),
            committed_at="2026-01-01T00:00:00.000000+00:00",
        )
    )
    snapshot = Snapshot(provider="codex", git_commits=records, partial=True)
    limit = encoded_size(snapshot.to_dict()) // 3
    pieces = split_partial_snapshot(snapshot, limit)
    assert len(pieces) >= 3
    assert all(
        piece.partial and encoded_size(piece.to_dict()) <= limit for piece in pieces
    )
    assert sorted(
        (row for piece in pieces for row in piece.git_commits),
        key=lambda row: row["fingerprint"],
    ) == sorted(records, key=lambda row: row["fingerprint"])

    private, public, _ = _keys(tmp_path)
    output = tmp_path / "git.snapshot"
    write_snapshot_file([snapshot], output, private)
    [restored] = read_snapshot_file(output, public)
    assert restored.partial
    assert restored.git_commits == snapshot.git_commits

    database = tmp_path / "usage.sqlite"
    engine = create_database_engine(database)
    try:
        ingest_snapshot(engine, restored)
        extracted = [
            row for item in extract_snapshots(database) for row in item.git_commits
        ]
        assert sorted(extracted, key=lambda row: row["fingerprint"]) == sorted(
            records, key=lambda row: row["fingerprint"]
        )
        cutoff = datetime(2026, 6, 1, tzinfo=UTC)
        preview = retain_before(engine, cutoff)
        assert preview.git_commits == 1
        assert len(_rows(engine)) == 41
        applied = retain_before(engine, cutoff, apply=True)
        assert applied.git_commits == 1
        assert len(_rows(engine)) == 40
    finally:
        engine.dispose()


def test_api_validates_and_stores_only_counters(tmp_path: Path) -> None:
    engine = create_database_engine(tmp_path / "usage.sqlite")
    endpoint = "/api/v1/snapshots"
    payload = Snapshot(
        provider="codex",
        git_commits=[_record(author_identity="hmac-sha256:" + "0" * 64)],
        partial=True,
    ).to_dict()
    try:
        with TestClient(create_app(engine, "test-token")) as client:
            assert client.post(endpoint, json=payload).status_code == 401
            headers = {"Authorization": "Bearer test-token"}
            for invalid in (
                {"fingerprint": CANARY},
                {"committed_at": "2026-08-25T10:30:00Z"},
                {"file": CANARY},
            ):
                candidate = deepcopy(payload)
                candidate["git_commits"][0].update(invalid)
                response = client.post(endpoint, json=candidate, headers=headers)
                assert response.status_code == 422
                assert response.json() == {"detail": "invalid_snapshot"}
                assert CANARY not in response.text
            assert (
                client.post(
                    endpoint, json={**payload, "partial": False}, headers=headers
                ).status_code
                == 422
            )
            response = client.post(endpoint, json=payload, headers=headers)
            assert response.status_code == 200
            assert client.get("/ready").status_code == 200
        assert len(_rows(engine)) == 1
    finally:
        engine.dispose()


# Reporting and the command line


def test_report_correlates_without_attributing(tmp_path: Path) -> None:
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        report = aggregate_git_activity(engine, UsageQuery())
        assert report.to_dict()["rows"] == []
        assert "No git activity in this window." in render_git_report(report)
        ingest_snapshot(
            engine,
            Snapshot(
                provider="codex",
                git_commits=[
                    _record(),
                    _record(
                        fingerprint=commit_fingerprint("b" * 40),
                        committed_at="2026-08-25T23:00:00.000000+00:00",
                    ),
                    _record(project="other", fingerprint=commit_fingerprint("c" * 40)),
                ],
                partial=True,
            ),
        )
        paris = aggregate_git_activity(
            engine,
            UsageQuery(
                filters=ReportFilters(projects=("service",)), timezone="Europe/Paris"
            ),
        ).to_dict()
        assert paris["notice"] == CORRELATION_NOTICE
        assert [(row["period"], row["commits"]) for row in paris["rows"]] == [
            ("2026-08-25", 1),
            ("2026-08-26", 1),
        ]
        assert paris["totals"]["conversations"] == 0
        assert paris["totals"]["tokens_per_commit"] is None
        assert paris["totals"]["lines_per_conversation"] is None
    finally:
        engine.dispose()


def test_cli_collect_and_report_git(
    tmp_path: Path,
    home: Path,
    rollout_factory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    codex_home = tmp_path / "codex"
    rollout_factory(codex_home)
    repo, _ = _repository(tmp_path / "service")
    real = collect_git_activity
    monkeypatch.setattr(
        _collection, "collect_git_activity", lambda s, m: real(s, m, now=NOW)
    )
    database = tmp_path / "usage.sqlite"
    runner = CliRunner()
    base = [
        "collect",
        "--provider",
        "codex",
        "--source",
        f"dev={codex_home}",
        "--database",
        str(database),
        "--git-repo",
        str(repo),
        "--git-repo",
        str(tmp_path / "missing"),
    ]

    machine = runner.invoke(app, [*base, "--json"])
    assert machine.exit_code == 0, machine.output
    assert json.loads(machine.stdout)["git_activity"] == {
        "repositories": 1,
        "commits": 3,
        "skipped": {"git_repository_unavailable": 1},
        "truncated": False,
    }
    human = runner.invoke(app, base)
    assert human.exit_code == 0, human.output
    assert "Git activity: 3 commit(s) from 1 repository" in human.output

    monkeypatch.delenv(git_activity.IDENTITY_KEY_ENV, raising=False)
    refused = runner.invoke(app, [*base, "--git-identity", "hmac"])
    assert refused.exit_code != 0
    assert "CLI_CONSUMPTION_IDENTITY_KEY" in refused.output

    report = ["report", "git", "--database", str(database), "--until", "2026-08-27"]
    as_json = runner.invoke(app, [*report, "--json"])
    assert as_json.exit_code == 0, as_json.output
    data = json.loads(as_json.stdout)
    assert data["schema"] == "cli-consumption/git-activity-report"
    assert data["notice"] == CORRELATION_NOTICE
    assert data["totals"]["commits"] == 3
    assert data["totals"]["conversations"] == 1
    assert data["totals"]["total_tokens"] > 0
    assert data["totals"]["tokens_per_commit"] == round(
        data["totals"]["total_tokens"] / 3, 2
    )
    assert data["totals"]["lines_per_conversation"] == 7
    as_text = runner.invoke(app, [*report, "--timezone", "Europe/Paris"])
    assert as_text.exit_code == 0, as_text.output
    assert CORRELATION_NOTICE in as_text.output
    assert "not a productivity measure" in as_text.output
    for option in (["--provider", "codex"], ["--by", "model"], ["--share-safe"]):
        rejected = runner.invoke(app, [*report, *option])
        assert rejected.exit_code != 0

    engine = create_database_engine(database)
    try:
        dump = json.dumps(_rows(engine))
    finally:
        engine.dispose()
    _assert_private(
        machine.output, human.output, as_json.output, as_text.output, dump, caplog.text
    )
    assert CANARY.encode() not in database.read_bytes()
    assert OWN_EMAIL.encode() not in database.read_bytes()


def test_cli_snapshot_create_carries_git_activity(
    tmp_path: Path, home: Path, rollout_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex"
    rollout_factory(codex_home)
    repo, _ = _repository(tmp_path / "service")
    real = collect_git_activity
    monkeypatch.setattr(
        _collection, "collect_git_activity", lambda s, m: real(s, m, now=NOW)
    )
    private, public, _ = _keys(tmp_path)
    output = tmp_path / "out.snapshot"
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "snapshot",
            "create",
            "--provider",
            "codex",
            "--source",
            f"dev={codex_home}",
            "--signing-key",
            str(private),
            "--output",
            str(output),
            "--git-repo",
            str(repo),
            "--git-identity",
            "raw",
        ],
    )
    assert result.exit_code == 0, result.output
    snapshots = read_snapshot_file(output, public)
    commits = [row for snapshot in snapshots for row in snapshot.git_commits]
    assert len(commits) == 3
    assert {row["author_identity"] for row in commits} == {f"raw:{OWN_EMAIL}"}
    assert all(snapshot.partial for snapshot in snapshots if snapshot.git_commits)
    assert CANARY.encode() not in output.read_bytes()
