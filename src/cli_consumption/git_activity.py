"""Read content-free commit counters from local git repositories (ADR 0014).

Only explicitly selected repositories are read: ``--git-repo`` paths, and with
``--git-activity`` the ``--project`` mapping prefixes. Git runs with a minimal
environment, no system or global configuration, no hooks, no pager, no external
diff or text conversion, a timeout, and a bounded output. Repositories that the
current user does not own are skipped, and ``safe.directory`` is never widened.

The commit identifier is reduced to a truncated, domain-separated SHA-256
fingerprint; messages, file names, branch names, and remote URLs are never kept.
File paths only cross this process as opaque bytes inside the ``--numstat``
stream and are discarded while it is parsed. Author emails are compared to the
local ``user.email`` and dropped unless optional identity is enabled.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from cli_consumption.models import (
    MAX_GIT_FILES,
    MAX_GIT_LINES,
    Snapshot,
)
from cli_consumption.timestamps import canonical_timestamp

GitAuthors = Literal["mine", "all"]
GitIdentity = Literal["off", "hmac", "raw"]

IDENTITY_KEY_ENV = "CLI_CONSUMPTION_IDENTITY_KEY"
MIN_IDENTITY_KEY_BYTES = 32
DEFAULT_WINDOW_DAYS = 30
MAX_WINDOW_DAYS = 366
MAX_REPOSITORIES = 64
MAX_COMMITS_PER_REPOSITORY = 10_000
MAX_LOG_COMMITS = 4 * MAX_COMMITS_PER_REPOSITORY
MAX_COMMITS = 20_000
COMMITS_PER_SNAPSHOT = 5_000
MAX_LOG_BYTES = 64 * 1024 * 1024
MAX_CONFIG_BYTES = 4 * 1024
GIT_TIMEOUT_SECONDS = 60.0
CONFIG_TIMEOUT_SECONDS = 10.0
FINGERPRINT_DOMAIN = b"cli-consumption/git-commit/v1\0"
IDENTITY_DOMAIN = b"cli-consumption/git-author/v1\0"
SAFE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/+-]*")
_EMAIL = re.compile(rb"[!-~]{1,320}")
_RAW_IDENTITY = re.compile(rb"[!-?A-~]{1,256}@[!-?A-~]{1,63}")
_OID = re.compile(rb"[0-9a-f]{40}|[0-9a-f]{64}")
_HEADER = b"\x1e"
_FIELD = b"\x1f"
# Each override neutralizes a repository setting that could run a program,
# rewrite history, or change the counters during `git log`.
_HARDENING = (
    "core.hooksPath=" + os.devnull,
    "core.fsmonitor=false",
    "core.pager=cat",
    "core.quotePath=true",
    "diff.external=",
    "diff.renames=false",
    "diff.algorithm=myers",
    "diff.ignoreSubmodules=dirty",
    "log.showSignature=false",
    "log.mailmap=false",
    "gpg.program=" + os.devnull,
    "i18n.logOutputEncoding=UTF-8",
    # Defense in depth only: a repository's `protocol.<name>.allow` outranks this.
    # GIT_ALLOW_PROTOCOL and GIT_NO_LAZY_FETCH (see `_environment`) are what stop
    # a partial clone from fetching missing blobs from a configured remote.
    "protocol.allow=never",
    "core.sshCommand=false",
)


class GitActivityError(ValueError):
    """An invalid git activity setting; the code never echoes input values."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class GitActivitySettings:
    """What to read. Disabled unless a repository or ``include_mappings`` is set."""

    repositories: tuple[Path, ...] = ()
    include_mappings: bool = False
    days: int = DEFAULT_WINDOW_DAYS
    authors: GitAuthors = "mine"
    identity: GitIdentity = "off"
    identity_key: bytes | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not 1 <= self.days <= MAX_WINDOW_DAYS:
            raise GitActivityError("git_window_invalid")
        if self.identity == "hmac" and (
            self.identity_key is None or len(self.identity_key) < MIN_IDENTITY_KEY_BYTES
        ):
            raise GitActivityError("git_identity_key_missing")

    @property
    def enabled(self) -> bool:
        return bool(self.repositories) or self.include_mappings


@dataclass(slots=True)
class GitActivityResult:
    """Collected commits and per-code skip counts, without paths or labels."""

    commits: list[dict[str, Any]] = field(default_factory=list)
    repositories: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    truncated: bool = False

    def skip(self, code: str) -> None:
        self.skipped[code] = self.skipped.get(code, 0) + 1

    def summary(self) -> dict[str, Any]:
        return {
            "repositories": self.repositories,
            "commits": len(self.commits),
            "skipped": dict(sorted(self.skipped.items())),
            "truncated": self.truncated,
        }


@dataclass(frozen=True, slots=True)
class _Candidate:
    path: Path
    label: str | None


class _GitFailure(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def settings_from_options(
    repositories: Iterable[str] | None,
    *,
    include_mappings: bool,
    days: int,
    authors: str,
    identity: str,
) -> GitActivitySettings:
    """Build settings from CLI values; the HMAC key comes from the environment."""
    if authors not in ("mine", "all"):
        raise GitActivityError("git_authors_invalid")
    if identity not in ("off", "hmac", "raw"):
        raise GitActivityError("git_identity_invalid")
    key = None
    if identity == "hmac":
        raw_key = os.environ.get(IDENTITY_KEY_ENV)
        key = raw_key.encode("utf-8") if raw_key else None
    return GitActivitySettings(
        repositories=tuple(
            Path(value).expanduser() for value in repositories or () if value
        ),
        include_mappings=include_mappings,
        days=days,
        authors=authors,  # type: ignore[arg-type]
        identity=identity,  # type: ignore[arg-type]
        identity_key=key,
    )


def collect_git_activity(
    settings: GitActivitySettings,
    mappings: list[tuple[str, str]],
    *,
    now: datetime | None = None,
) -> GitActivityResult:
    """Read bounded counters from every selected repository."""
    result = GitActivityResult()
    if not settings.enabled:
        return result
    executable = _find_git()
    if executable is None:
        result.skip("git_unavailable")
        return result
    since = (now or datetime.now(UTC)) - timedelta(days=settings.days)
    candidates = list(_candidates(settings, mappings))
    if len(candidates) > MAX_REPOSITORIES:
        result.truncated = True
        candidates = candidates[:MAX_REPOSITORIES]
    seen_roots: set[Path] = set()
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for candidate in candidates:
        try:
            root = _repository_root(executable, candidate.path)
            if root in seen_roots:
                continue
            seen_roots.add(root)
            label = candidate.label or _origin_label(executable, root)
            own_email = (
                _own_email(executable, root) if settings.authors == "mine" else None
            )
            commits, truncated = _read_commits(
                executable,
                root,
                label,
                since,
                own_email=own_email,
                settings=settings,
                limit=min(MAX_COMMITS_PER_REPOSITORY, MAX_COMMITS - len(merged)),
            )
        except _GitFailure as failure:
            result.skip(failure.code)
            continue
        result.repositories += 1
        result.truncated |= truncated
        for commit in commits:
            key = (commit["project"], commit["fingerprint"])
            merged[key] = join_commits(merged[key], commit) if key in merged else commit
        if len(merged) >= MAX_COMMITS:
            result.truncated = True
            break
    result.commits = [merged[key] for key in sorted(merged)]
    return result


def git_activity_snapshots(
    provider: str, commits: list[dict[str, Any]]
) -> list[Snapshot]:
    """Wrap commits in bounded partial snapshots under a collected provider.

    The provider only satisfies the snapshot envelope; git counters are
    provider-neutral and a partial snapshot never replaces conversation data.
    """
    return [
        Snapshot(
            provider=provider,
            git_commits=commits[start : start + COMMITS_PER_SNAPSHOT],
            partial=True,
        )
        for start in range(0, len(commits), COMMITS_PER_SNAPSHOT)
    ]


def join_commits(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """Apply the storage merge rule in memory (see ``merge_git_commits``)."""
    identities = [
        value
        for value in (left.get("author_identity"), right.get("author_identity"))
        if value is not None
    ]
    return {
        "project": left["project"],
        "fingerprint": left["fingerprint"],
        "committed_at": min(left["committed_at"], right["committed_at"]),
        "additions": max(left["additions"], right["additions"]),
        "deletions": max(left["deletions"], right["deletions"]),
        "files_changed": max(left["files_changed"], right["files_changed"]),
        "author_identity": min(identities) if identities else None,
    }


def commit_fingerprint(object_id: str) -> str:
    """Return the stored 128-bit fingerprint of a commit identifier."""
    digest = hashlib.sha256(FINGERPRINT_DOMAIN + object_id.encode("ascii"))
    return digest.hexdigest()[:32]


def repository_label(url: str) -> str | None:
    """Derive the project label from a remote URL, as Codex git labels do.

    Only the last path segment survives, without ``.git``. Scheme, host,
    credentials, owner, query, and fragment are discarded. Unsafe or ambiguous
    values yield ``None``.
    """
    value = url.strip()
    if not value or len(value) > 2048 or any(ord(char) < 32 for char in value):
        return None
    if "://" in value:
        try:
            path = urlsplit(value).path
        except ValueError:
            return None
    elif re.match(r"^[^/\\]+:", value) and not re.match(r"^[A-Za-z]:[/\\]", value):
        # scp-like syntax: [user@]host:path
        path = value.split(":", 1)[1]
    else:
        path = value
    segments = [part for part in re.split(r"[/\\]", path) if part]
    if not segments:
        return None
    slug = segments[-1]
    if slug.endswith(".git"):
        slug = slug[:-4]
    if (
        not slug
        or slug in {".", ".."}
        or len(slug) > 255
        or not SAFE_LABEL.fullmatch(slug)
    ):
        return None
    return slug


def mapped_label(path: Path, mappings: list[tuple[str, str]]) -> str | None:
    """Return the longest ``--project`` mapping that covers ``path``."""
    normalized = str(path).replace("\\", "/").rstrip("/")
    for name, prefix in sorted(mappings, key=lambda item: len(item[1]), reverse=True):
        candidate = prefix.replace("\\", "/").rstrip("/")
        if normalized == candidate or normalized.startswith(candidate + "/"):
            return name
    return None


def _candidates(
    settings: GitActivitySettings, mappings: list[tuple[str, str]]
) -> Iterator[_Candidate]:
    resolved = [(name, _resolve(prefix)) for name, prefix in mappings]
    usable = [(name, str(path)) for name, path in resolved if path is not None]
    if settings.include_mappings:
        for name, path in resolved:
            if path is not None:
                yield _Candidate(path, name)
    for repository in settings.repositories:
        path = _resolve(str(repository))
        if path is None:
            yield _Candidate(repository, None)
            continue
        yield _Candidate(path, mapped_label(path, usable))


def _resolve(value: str) -> Path | None:
    try:
        return Path(value).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return None


def _repository_root(executable: str, path: Path) -> Path:
    if not path.is_absolute() or not path.is_dir():
        raise _GitFailure("git_repository_unavailable")
    _require_owned(path)
    git_dir = path / ".git"
    if not git_dir.exists():
        # Only a work tree root is read, never an enclosing repository.
        raise _GitFailure("git_not_repository_root")
    _require_owned(git_dir)
    output = _run_git(
        executable,
        path,
        ["rev-parse", "--show-toplevel"],
        timeout=CONFIG_TIMEOUT_SECONDS,
        limit=MAX_CONFIG_BYTES,
    )
    if output is None:
        raise _GitFailure("git_repository_refused")
    try:
        top = Path(os.fsdecode(_line(output))).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise _GitFailure("git_repository_refused") from None
    if top != path:
        raise _GitFailure("git_not_repository_root")
    # A `.git` file may point elsewhere: the directories git really reads must be
    # the user's too.
    for query in ("--absolute-git-dir", "--git-common-dir"):
        output = _run_git(
            executable,
            path,
            ["rev-parse", "--path-format=absolute", query],
            timeout=CONFIG_TIMEOUT_SECONDS,
            limit=MAX_CONFIG_BYTES,
        )
        if not output:
            raise _GitFailure("git_repository_refused")
        _require_owned(Path(os.fsdecode(_line(output))))
    return path


def _line(output: bytes) -> bytes:
    """Remove only the newline git appends; a path may itself end with one."""
    return output[:-1] if output.endswith(b"\n") else output


def _require_owned(path: Path) -> None:
    getuid = getattr(os, "getuid", None)
    if getuid is None:  # pragma: no cover - Windows relies on git's own check
        return
    try:
        owner = path.lstat().st_uid
    except OSError:
        raise _GitFailure("git_repository_unavailable") from None
    if owner != getuid():
        raise _GitFailure("git_repository_untrusted")


def _origin_label(executable: str, root: Path) -> str:
    output = _run_git(
        executable,
        root,
        ["config", "--local", "--get", "remote.origin.url"],
        timeout=CONFIG_TIMEOUT_SECONDS,
        limit=MAX_CONFIG_BYTES,
    )
    label = None
    if output:
        try:
            label = repository_label(output.decode("utf-8").strip())
        except UnicodeDecodeError:
            label = None
    if label is None:
        raise _GitFailure("git_origin_unavailable")
    return label


def _own_email(executable: str, root: Path) -> bytes:
    # Only the user's global configuration (with its includes, so `includeIf`
    # still applies to this root) defines `user.email`: a repository's own config
    # cannot claim to be the user. Reading a value executes nothing; it is
    # compared in memory and never stored or printed.
    output = _run_git(
        executable,
        root,
        ["config", "--global", "--includes", "--get", "user.email"],
        timeout=CONFIG_TIMEOUT_SECONDS,
        limit=MAX_CONFIG_BYTES,
        user_config=True,
    )
    email = (output or b"").strip().lower()
    if not _EMAIL.fullmatch(email):
        raise _GitFailure("git_author_email_unavailable")
    return email


def _read_commits(
    executable: str,
    root: Path,
    label: str,
    since: datetime,
    *,
    own_email: bytes | None,
    settings: GitActivitySettings,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    if limit <= 0:
        return [], True
    arguments = [
        "log",
        "--branches",
        "--remotes",
        "--no-merges",
        "--no-renames",
        "--no-textconv",
        "--no-ext-diff",
        "--no-color",
        "--no-show-signature",
        "--ignore-submodules=dirty",
        "--numstat",
        "-z",
        "--format=tformat:%x1e%H%x1f%ct%x1f%ae",
        f"--since=@{int(since.timestamp())}",
        # A commit filtered out below still counts against git's own bound.
        f"--max-count={MAX_LOG_COMMITS}",
    ]
    commits: list[dict[str, Any]] = []
    state = _StreamState()

    def consume(chunk: bytes) -> bool:
        for commit in state.feed(chunk):
            record = _record(commit, label, own_email, settings, since)
            if record is not None:
                commits.append(record)
                if len(commits) >= limit:
                    return False
        return True

    outcome = _stream_git(executable, root, arguments, consume)
    if outcome == "failed":
        raise _GitFailure("git_log_failed")
    if outcome == "complete":
        for commit in state.finish():
            record = _record(commit, label, own_email, settings, since)
            if record is not None and len(commits) < limit:
                commits.append(record)
    # A stopped stream drops the commit being parsed, whose counters may be partial.
    bounded = outcome != "complete" or state.headers >= MAX_LOG_COMMITS
    return commits, bounded or len(commits) >= limit


@dataclass(slots=True)
class _ParsedCommit:
    object_id: bytes
    committed: int
    email: bytes
    additions: int = 0
    deletions: int = 0
    files: int = 0


class _StreamState:
    """Incremental parser of ``git log --numstat -z`` with a fixed header."""

    def __init__(self) -> None:
        self.buffer = b""
        self.current: _ParsedCommit | None = None
        self.skip_paths = 0
        self.invalid = False
        self.headers = 0

    def feed(self, chunk: bytes) -> Iterator[_ParsedCommit]:
        self.buffer += chunk
        *tokens, self.buffer = self.buffer.split(b"\0")
        for token in tokens:
            yield from self._token(token)

    def finish(self) -> Iterator[_ParsedCommit]:
        if self.buffer:
            yield from self._token(self.buffer)
            self.buffer = b""
        if self.current is not None and not self.invalid:
            yield self.current
        self.current = None

    def _token(self, token: bytes) -> Iterator[_ParsedCommit]:
        if self.skip_paths:
            self.skip_paths -= 1
            return
        if token.startswith(_HEADER):
            if self.current is not None and not self.invalid:
                yield self.current
            self.headers += 1
            self.current = self._header(token[1:])
            self.invalid = self.current is None
            return
        if token.startswith(b"\n"):
            token = token[1:]
        if not token:
            return
        if self.current is None:
            return
        parts = token.split(b"\t", 2)
        if len(parts) != 3:
            self.invalid = True
            return
        added, deleted, path = parts
        if not path:
            # Rename form despite --no-renames: skip both path tokens.
            self.skip_paths = 2
        commit = self.current
        commit.files = min(MAX_GIT_FILES, commit.files + 1)
        if added == b"-" and deleted == b"-":
            return  # binary change: counted as a changed file without lines
        if not (added.isdigit() and deleted.isdigit()):
            self.invalid = True
            return
        commit.additions = min(MAX_GIT_LINES, commit.additions + int(added))
        commit.deletions = min(MAX_GIT_LINES, commit.deletions + int(deleted))

    @staticmethod
    def _header(value: bytes) -> _ParsedCommit | None:
        parts = value.split(_FIELD, 2)
        if len(parts) != 3:
            return None
        object_id, committed, email = parts
        if not _OID.fullmatch(object_id) or not committed.isdigit():
            return None
        return _ParsedCommit(object_id, int(committed), email.strip().lower())


def _record(
    commit: _ParsedCommit,
    label: str,
    own_email: bytes | None,
    settings: GitActivitySettings,
    since: datetime,
) -> dict[str, Any] | None:
    if own_email is not None and commit.email != own_email:
        return None
    try:
        instant = datetime.fromtimestamp(commit.committed, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    # The window ends one day after collection: a future date is a forged clock.
    if not since <= instant <= since + timedelta(days=settings.days + 1):
        return None
    return {
        "project": label,
        "fingerprint": commit_fingerprint(commit.object_id.decode("ascii")),
        "committed_at": canonical_timestamp(
            instant.replace(minute=0, second=0, microsecond=0)
        ),
        "additions": commit.additions,
        "deletions": commit.deletions,
        "files_changed": commit.files,
        "author_identity": _identity(commit.email, settings),
    }


def _identity(email: bytes, settings: GitActivitySettings) -> str | None:
    if settings.identity == "off" or not _EMAIL.fullmatch(email):
        return None
    if settings.identity == "raw":
        if not _RAW_IDENTITY.fullmatch(email):
            return None
        return "raw:" + email.decode("ascii")
    key = settings.identity_key or b""
    digest = hmac.new(key, IDENTITY_DOMAIN + email, hashlib.sha256)
    return "hmac-sha256:" + digest.hexdigest()


def _environment(root: Path, *, user_config: bool) -> dict[str, str]:
    """Return the only variables git sees; nothing else is inherited."""
    environment = {
        "PATH": _absolute_path(),
        "LC_ALL": "C",
        "LANG": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
        "GIT_CEILING_DIRECTORIES": str(root.parent),
        "GIT_DISCOVERY_ACROSS_FILESYSTEM": "0",
        "GIT_NO_LAZY_FETCH": "1",
        # An empty allow list forbids every transport, overriding repository config.
        "GIT_ALLOW_PROTOCOL": "",
    }
    for name in ("SYSTEMROOT", "WINDIR", "TMPDIR", "TEMP", "TMP"):
        if name in os.environ:
            environment[name] = os.environ[name]
    if user_config:
        # Only `git config --get user.email` reads the user's own configuration.
        for name in ("HOME", "XDG_CONFIG_HOME", "USERPROFILE"):
            if name in os.environ:
                environment[name] = os.environ[name]
    else:
        environment["GIT_CONFIG_GLOBAL"] = os.devnull
        environment["HOME"] = str(root)
    return environment


def _find_git() -> str | None:
    """Return git from an absolute PATH entry; the current directory never counts."""
    name = "git.exe" if os.name == "nt" else "git"
    for entry in _absolute_path().split(os.pathsep):
        if not os.path.isabs(entry):
            continue  # an empty PATH splits into one relative entry
        candidate = os.path.join(entry, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _absolute_path() -> str:
    """Return PATH without relative entries, which would resolve in the repository."""
    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    return os.pathsep.join(entry for entry in entries if os.path.isabs(entry))


def _command(executable: str, root: Path, arguments: list[str]) -> list[str]:
    command = [executable, "--no-pager", "--no-replace-objects"]
    for setting in _HARDENING:
        command += ["-c", setting]
    return [*command, "-C", str(root), *arguments]


def _run_git(
    executable: str,
    root: Path,
    arguments: list[str],
    *,
    timeout: float,
    limit: int,
    user_config: bool = False,
) -> bytes | None:
    """Run a short git query; any failure, timeout, or overflow returns None."""
    chunks: list[bytes] = []
    size = 0

    def consume(chunk: bytes) -> bool:
        nonlocal size
        size += len(chunk)
        chunks.append(chunk)
        return size <= limit

    outcome = _stream_git(
        executable,
        root,
        arguments,
        consume,
        timeout=timeout,
        limit=limit + 1,
        user_config=user_config,
    )
    return b"".join(chunks) if outcome == "complete" else None


def _stream_git(
    executable: str,
    root: Path,
    arguments: list[str],
    consume: Callable[[bytes], bool],
    *,
    timeout: float | None = None,
    limit: int | None = None,
    user_config: bool = False,
) -> Literal["complete", "stopped", "failed"]:
    """Stream bounded stdout to ``consume``; stderr is discarded, never logged.

    Returns ``stopped`` when the consumer, the byte bound, or the deadline ends
    the read early, and ``failed`` when git exits with an error.
    """
    try:
        process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            _command(executable, root, arguments),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_environment(root, user_config=user_config),
            cwd=root,
            close_fds=True,
            start_new_session=os.name == "posix",
        )
    except OSError:
        return "failed"
    if process.stdout is None:  # pragma: no cover - stdout is always a pipe
        _terminate(process)
        return "failed"
    deadline = time.monotonic() + (GIT_TIMEOUT_SECONDS if timeout is None else timeout)
    limit = MAX_LOG_BYTES if limit is None else limit
    expired = threading.Event()

    def kill_on_deadline() -> None:
        if not expired.wait(max(0.0, deadline - time.monotonic())):
            expired.set()
            _terminate(process)

    watchdog = threading.Thread(target=kill_on_deadline, daemon=True)
    watchdog.start()
    stopped = False
    read = 0
    try:
        while True:
            chunk = os.read(process.stdout.fileno(), 64 * 1024)
            if not chunk:
                break
            remaining = limit - read
            read += len(chunk)
            if len(chunk) > remaining:
                # Parse the prefix within the bound; the partial tail is dropped.
                if remaining > 0:
                    consume(chunk[:remaining])
                stopped = True
                break
            if not consume(chunk):
                stopped = True
                break
    finally:
        timed_out = expired.is_set()
        expired.set()
        if stopped or timed_out:
            _terminate(process)
        process.stdout.close()
        try:
            returncode = process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _terminate(process)
            returncode = process.wait()
        watchdog.join(timeout=1)
    if stopped or timed_out:
        return "stopped"
    return "complete" if returncode == 0 else "failed"


def _terminate(process: subprocess.Popen[bytes]) -> None:
    # Git runs in its own session: kill any helper holding stdout open too.
    killpg = getattr(os, "killpg", None)
    if killpg is not None:
        with contextlib.suppress(OSError):
            killpg(process.pid, signal.SIGKILL)
    if process.poll() is not None:
        return
    with contextlib.suppress(OSError):
        process.kill()
