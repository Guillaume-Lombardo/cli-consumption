from __future__ import annotations

import json
import os
import platform
import re
import secrets
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from types import ModuleType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Literal,
    Never,
    Protocol,
    TextIO,
    TypedDict,
    cast,
)

import typer
from sqlalchemy.engine import Engine

from cli_consumption import __version__
from cli_consumption.adapters._incremental import (
    MAX_INCREMENTAL_BATCHES,
    is_batchable_limit,
)
from cli_consumption.adapters._shared import ProviderDataLimitError
from cli_consumption.adapters.base import (
    CollectionBatch,
    IncrementalAdapter,
    UnsupportedProviderFormat,
)
from cli_consumption.adapters.registry import (
    ADAPTER_SPECS,
    PROVIDER_HOME_UNAVAILABLE,
    AdapterSpec,
    detect_local_sources,
    diagnose_provider,
    has_provider_data,
    resolve_adapter_spec,
)
from cli_consumption.dashboard import (
    MAX_DASHBOARD_ESTIMATED_BYTES,
    MAX_DASHBOARD_INDEX_BYTES,
    MAX_DASHBOARD_RECORDS,
    DashboardLimitError,
    generate_dashboard,
)
from cli_consumption.exporting import export_csv
from cli_consumption.file_parse_cache import (
    ACTIVE_NORMALIZATION_VERSION,
    local_file_cache,
)
from cli_consumption.git_activity import (
    GitActivityError,
    GitActivityResult,
    GitActivitySettings,
    collect_git_activity,
    git_activity_snapshots,
    settings_from_options,
)
from cli_consumption.models import Snapshot, SnapshotValidationError
from cli_consumption.reporting import parse_export_window
from cli_consumption.retention import retain_before
from cli_consumption.snapshot_extraction import (
    SnapshotExtractionError,
    extract_snapshots,
)
from cli_consumption.storage import (
    MissingOptionalDependencyError,
    create_database_engine,
    ingest_snapshot,
    initialize_database,
    validate_snapshot,
)
from cli_consumption.usage_report import (
    Breakdown,
    ReportView,
    UsageQuery,
    UsageQueryError,
    UsageReport,
    aggregate_usage,
    parse_report_window,
    report_filters,
    resolve_timezone,
)

if TYPE_CHECKING:
    from cli_consumption.sync import SyncClient

MAX_INCREMENTAL_STAGING_BYTES = 4 * 1024 * 1024 * 1024
GIT_ACTIVITY_LABEL = "git-activity"

app = typer.Typer(
    name="cli-consumption",
    help="Analyze AI coding CLI consumption without exporting conversation content.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)
snapshot_app = typer.Typer(
    help="Create and ingest signed, compressed metadata-only snapshot files.",
    no_args_is_help=True,
)
app.add_typer(snapshot_app, name="snapshot")
analytics_app = typer.Typer(help="Import and read vendor-reported usage.")
app.add_typer(analytics_app, name="claude-code-analytics")


class _GitAuthors(StrEnum):
    MINE = "mine"
    ALL = "all"


class _GitIdentity(StrEnum):
    OFF = "off"
    HMAC = "hmac"
    RAW = "raw"


GitRepoOption = Annotated[
    list[str] | None,
    typer.Option(
        "--git-repo",
        help=(
            "Git work tree root whose commit counters are collected; its label "
            "comes from --project or the origin URL. Repeatable."
        ),
    ),
]
GitActivityOption = Annotated[
    bool,
    typer.Option(
        "--git-activity",
        help="Also collect commit counters from --project prefixes that are git roots.",
    ),
]
GitDaysOption = Annotated[
    int,
    typer.Option("--git-days", min=1, max=366, help="Commit window in days."),
]
GitAuthorsOption = Annotated[
    _GitAuthors,
    typer.Option(
        "--git-authors",
        help="Count only commits by the local user.email, or every author.",
    ),
]
GitIdentityOption = Annotated[
    _GitIdentity,
    typer.Option(
        "--git-identity",
        help=(
            "Store no commit author (off), a keyed pseudonym from "
            "CLI_CONSUMPTION_IDENTITY_KEY (hmac), or the author email (raw)."
        ),
    ),
]
_GIT_SETTING_MESSAGES = {
    "git_identity_key_missing": (
        "--git-identity hmac requires CLI_CONSUMPTION_IDENTITY_KEY with at least "
        "32 bytes."
    ),
}


def _git_settings(
    repositories: list[str] | None,
    activity: bool,
    days: int,
    authors: _GitAuthors,
    identity: _GitIdentity,
) -> GitActivitySettings:
    try:
        return settings_from_options(
            repositories,
            include_mappings=activity,
            days=days,
            authors=authors.value,
            identity=identity.value,
        )
    except GitActivityError as error:
        raise typer.BadParameter(
            _GIT_SETTING_MESSAGES.get(error.code, "Invalid git activity options.")
        ) from None


def _git_plans(
    plans: list[_PlannedCollection],
    mappings: list[tuple[str, str]],
    settings: GitActivitySettings,
) -> tuple[list[_PlannedCollection], GitActivityResult | None]:
    """Collect git counters and wrap them as already collected partial plans."""
    if not settings.enabled:
        return [], None
    try:
        result = collect_git_activity(settings, mappings)
    except Exception:  # Repository errors are untrusted and stay generic.
        result = GitActivityResult()
        result.skip("git_collection_failed")
    # The envelope provider is any collected one; git counters are provider-neutral.
    spec = plans[0].spec if plans else ADAPTER_SPECS[0]
    return [
        _PlannedCollection(spec, [], snapshot, False, git=True)
        for snapshot in git_activity_snapshots(spec.name, result.commits)
    ], result


def _git_summary_line(result: GitActivityResult) -> str:
    skipped = ", ".join(
        f"{count} {code}" for code, count in sorted(result.skipped.items())
    )
    return (
        f"Git activity: {len(result.commits)} commit(s) from "
        f"{result.repositories} repositor{'y' if result.repositories == 1 else 'ies'}"
        + (f"; skipped {skipped}" if skipped else "")
        + ("; bounded, older commits omitted" if result.truncated else "")
        + "."
    )


def _bounded_git_parts(snapshots: list[Snapshot], client: Any) -> list[Snapshot]:
    """Split git counter snapshots to the collector's request bound.

    Each commit fits alone, so a git snapshot never fails for its size.
    """
    from cli_consumption.snapshot_split import split_partial_snapshot
    from cli_consumption.sync import request_size

    if not any(snapshot.git_commits for snapshot in snapshots):
        return snapshots
    max_bytes = client.max_request_bytes
    return [
        part
        for snapshot in snapshots
        for part in (
            split_partial_snapshot(snapshot, max_bytes, measure=request_size)
            if snapshot.git_commits
            else [snapshot]
        )
    ]


def _snapshot_label(snapshot: Snapshot) -> str:
    return GIT_ACTIVITY_LABEL if snapshot.git_commits else snapshot.provider


class CollectionFailure(RuntimeError):
    """A classified provider failure containing only bounded presentation fields."""

    def __init__(self, provider: str, code: str, message: str) -> None:
        self.provider = provider
        self.code = code
        self.message = message
        super().__init__(code)


class IncrementalIngestion(TypedDict):
    provider: str
    batched: bool
    batches: int
    received: int
    written: int
    skipped: int
    malformed: int
    batch_duplicates: int
    oversized: int


IncrementalTrigger = Literal["requested", "automatic"]


class _AggregateLimitExceeded(Exception):
    """An incremental-capable provider exceeded a limit that bounded batches avoid."""


class _BatchCounter:
    """Count batches across one command against ``MAX_INCREMENTAL_BATCHES``."""

    def __init__(self) -> None:
        self.count = 0


BatchStreams = list[tuple["_PlannedCollection", Iterator[CollectionBatch]]]


@dataclass(frozen=True, slots=True)
class _PlannedCollection:
    """One provider's collection plan: a collected snapshot or deferred batches."""

    spec: AdapterSpec
    sources: list[tuple[str, Path]]
    snapshot: Snapshot | None
    batched: bool
    # Git counters ride in partial snapshots under the first planned provider.
    git: bool = False

    @property
    def label(self) -> str:
        return GIT_ACTIVITY_LABEL if self.git else self.spec.name


class _ServerProcess(Protocol):
    should_exit: bool

    def run(self) -> None: ...


class _BoundedStagingWriter:
    """Count UTF-8 metadata bytes before writing them to strict staging."""

    def __init__(self, handle: TextIO, consumed: int) -> None:
        self.handle = handle
        self.consumed = consumed

    def write(self, value: str) -> int:
        size = len(value.encode("utf-8"))
        if self.consumed + size > MAX_INCREMENTAL_STAGING_BYTES:
            raise ProviderDataLimitError("provider_incremental_staging_limit_exceeded")
        self.consumed += size
        return self.handle.write(value)


def version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit


def _open_database(database: str | Path) -> Engine:
    try:
        return create_database_engine(database)
    except MissingOptionalDependencyError as error:
        raise typer.BadParameter(str(error)) from None


@app.callback()
def main(
    version: Annotated[
        bool | None,
        typer.Option("--version", callback=version_callback, is_eager=True),
    ] = None,
) -> None:
    """Collect locally, consolidate offline, or send snapshots to an API."""


@app.command()
def providers(
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Check local provider formats and emit deterministic JSON.",
        ),
    ] = False,
) -> None:
    """Show supported CLI adapters and check local format compatibility."""
    if json_output:
        payload = {
            # Schema 3 adds `issues` and the `oversized` status.
            "schema_version": 3,
            "providers": [diagnose_provider(spec).to_dict() for spec in ADAPTER_SPECS],
        }
        typer.echo(json.dumps(payload, sort_keys=True, separators=(",", ":")))
        return
    typer.echo("all      auto-detect supported providers")
    for spec in ADAPTER_SPECS:
        separator = " " * max(1, 9 - len(spec.name))
        warning = (
            f" ({PROVIDER_HOME_UNAVAILABLE})"
            if detect_local_sources(spec).home_unavailable
            else ""
        )
        typer.echo(f"{spec.name}{separator}{spec.support}{warning}")


@app.command()
def retry_links(
    source: Annotated[
        list[Path],
        typer.Option("--source", help="Copilot CLI home. Repeat to scan copies."),
    ],
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit aggregate observations and coverage.")
    ] = False,
) -> None:
    """Inspect explicit retry links in qualified local journals without storing them."""
    from cli_consumption.adapters.copilot import CopilotAdapter

    try:
        report = CopilotAdapter().inspect_retry_links(source)
    except ProviderDataLimitError:
        error = "provider_limit_exceeded"
    except (OSError, ValueError):
        error = "provider_source_unavailable"
    else:
        if json_output:
            typer.echo(json.dumps(report, sort_keys=True, separators=(",", ":")))
        else:
            typer.echo(
                "Retry observations "
                "(operational, independent of quality and productivity)"
            )
            for label, key in (
                ("Linked user-turn retries", "linked_user_turn_retries"),
                (
                    "Linked permission-recovery retries",
                    "linked_permission_recovery_retries",
                ),
                ("Journals with a supported prefix", "journals_with_supported_prefix"),
                ("Unavailable sessions or journal paths", "unavailable_journals"),
                ("Recovery episodes observed", "observed_recovery_episodes"),
                ("Recovery episodes unresolved", "unresolved_recovery_episodes"),
            ):
                value = report[key]
                typer.echo(f"{label}  {value if value is not None else 'n/d'}")
        return
    typer.echo(json.dumps({"error": error}) if json_output else error, err=True)
    raise typer.Exit(2)


@app.command()
def collect(
    source: Annotated[
        list[str] | None,
        typer.Option(
            "--source",
            "-s",
            help="[LABEL=]PROVIDER_HOME. Repeat to consolidate copied machine data.",
        ),
    ] = None,
    database: Annotated[
        str,
        typer.Option(
            "--database",
            "-d",
            envvar="CLI_CONSUMPTION_DATABASE",
            help="SQLite path or SQLAlchemy PostgreSQL URL.",
        ),
    ] = "cli-consumption.sqlite",
    provider: Annotated[
        str, typer.Option(help="CLI provider to collect, or 'all' to auto-detect.")
    ] = "codex",
    project: Annotated[
        list[str] | None,
        typer.Option(
            "--project",
            help="NAME=PATH_PREFIX project mapping. Longest matching prefix wins.",
        ),
    ] = None,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict",
            help="Refuse ingestion when any malformed provider record was skipped.",
        ),
    ] = False,
    incremental: Annotated[
        bool | None,
        typer.Option(
            "--incremental/--no-incremental",
            help=(
                "Force bounded, restart-safe batches for supported providers, or "
                "forbid the automatic switch to batches when a supported provider "
                "exceeds a collection limit that batches avoid."
            ),
            show_default="automatic",
        ),
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit a deterministic JSON result.")
    ] = False,
    full: Annotated[
        bool, typer.Option("--full", help="Reparse every provider file.")
    ] = False,
    cache_stats: Annotated[
        bool,
        typer.Option("--cache-stats", help="Print the reused file count to stderr."),
    ] = False,
    git_repo: GitRepoOption = None,
    git_activity: GitActivityOption = False,
    git_days: GitDaysOption = 30,
    git_authors: GitAuthorsOption = _GitAuthors.MINE,
    git_identity: GitIdentityOption = _GitIdentity.OFF,
) -> None:
    """Collect one or more local/copied CLI data directories into SQL storage."""
    git = _git_settings(git_repo, git_activity, git_days, git_authors, git_identity)
    with local_file_cache(database, full=full) as cache:
        _collect_local(
            source, database, provider, project, strict, incremental, json_output, git
        )
        if cache is not None:
            cache.publish()
        if cache_stats:
            hits = cache.hits if cache is not None else 0
            typer.echo(f"Reused {hits} provider file parse(s).", err=True)


def _collect_local(
    source: list[str] | None,
    database: str,
    provider: str,
    project: list[str] | None,
    strict: bool,
    incremental: bool | None,
    json_output: bool,
    git: GitActivitySettings | None = None,
) -> None:
    git = git or GitActivitySettings()
    if incremental:
        plans, mappings = _plan_collection(provider, source, project, mode="forced")
        git_plans, git_result = _git_plans(plans, mappings, git)
        _collect_incrementally(
            plans + git_plans,
            mappings,
            database,
            strict=strict,
            json_output=json_output,
            trigger="requested",
            git_result=git_result,
        )
        return
    try:
        plans, mappings = _plan_collection(
            provider, source, project, mode=_collection_mode(incremental)
        )
    except CollectionFailure as error:
        _abort_collection(error, json_output=json_output)
    git_plans, git_result = _git_plans(plans, mappings, git)
    if any(plan.batched for plan in plans):
        _collect_incrementally(
            plans + git_plans,
            mappings,
            database,
            strict=strict,
            json_output=json_output,
            trigger="automatic",
            git_result=git_result,
        )
        return
    plans = plans + git_plans
    snapshots = [plan.snapshot for plan in plans if plan.snapshot is not None]
    if strict and any(snapshot.malformed_records for snapshot in snapshots):
        raise typer.BadParameter(
            "--strict refused snapshots containing malformed provider records"
        )
    engine = _open_database(database)
    try:
        results = []
        for snapshot in snapshots:
            try:
                result = ingest_snapshot(engine, snapshot, record_unchanged=False)
            except SnapshotValidationError as error:
                _abort_collection(
                    _snapshot_failure(snapshot.provider, error),
                    json_output=json_output,
                )
            results.append((snapshot, result))
    finally:
        engine.dispose()
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "ingestions": [
                        {
                            "provider": snapshot.provider,
                            "run_id": result.run_id,
                            "received": result.received,
                            "written": result.written,
                            "skipped": result.skipped,
                            "malformed": snapshot.malformed_records,
                            "duplicates": snapshot.duplicate_conversations,
                        }
                        for snapshot, result in results
                        if not snapshot.git_commits
                    ],
                    **(
                        {"git_activity": git_result.summary()}
                        if git_result is not None
                        else {}
                    ),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return
    for snapshot, result in results:
        if snapshot.git_commits:
            continue
        run_label = f" {result.run_id}" if result.run_id is not None else ""
        typer.echo(
            f"Ingestion {snapshot.provider}{run_label}: "
            f"{result.written} written, {result.skipped} unchanged, "
            f"{snapshot.malformed_records} malformed skipped."
        )
    if git_result is not None:
        typer.echo(_git_summary_line(git_result))


@snapshot_app.command("create")
def snapshot_create(
    signing_key: Annotated[Path, typer.Option(help="Ed25519 private key in PEM form.")],
    output: Annotated[Path, typer.Option("--output", "-o")],
    source: Annotated[
        list[str] | None,
        typer.Option("--source", "-s", help="[LABEL=]PROVIDER_HOME. Repeat as needed."),
    ] = None,
    provider: Annotated[
        str, typer.Option(help="CLI provider to collect, or 'all' to auto-detect.")
    ] = "codex",
    project: Annotated[
        list[str] | None,
        typer.Option("--project", help="NAME=PATH_PREFIX project mapping."),
    ] = None,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict",
            help="Refuse creation when any malformed provider record was skipped.",
        ),
    ] = False,
    incremental: Annotated[
        bool | None,
        typer.Option(
            "--incremental/--no-incremental",
            help=(
                "Force bounded, restart-safe batches for supported providers, or "
                "forbid the automatic switch to batches when a supported provider "
                "exceeds a collection limit that batches avoid."
            ),
            show_default="automatic",
        ),
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit a deterministic JSON result.")
    ] = False,
    git_repo: GitRepoOption = None,
    git_activity: GitActivityOption = False,
    git_days: GitDaysOption = 30,
    git_authors: GitAuthorsOption = _GitAuthors.MINE,
    git_identity: GitIdentityOption = _GitIdentity.OFF,
) -> None:
    """Collect metadata and write authenticated offline snapshot files.

    A store that needs bounded batches is written as partial snapshots, packed into
    one file or, beyond one file's bounds, into numbered ``.part-NNNN`` files.
    """
    from cli_consumption.snapshot_files import (
        SnapshotFileError,
        is_part_name,
        write_snapshot_file,
    )

    git = _git_settings(git_repo, git_activity, git_days, git_authors, git_identity)
    if is_part_name(output.name):
        _abort_snapshot("snapshot_file_invalid", json_output=json_output)
    try:
        plans, mappings = _plan_collection(
            provider, source, project, mode=_collection_mode(incremental)
        )
    except CollectionFailure as error:
        _abort_snapshot(error.code, json_output=json_output)
    except Exception:
        _abort_snapshot("local_collection_failed", json_output=json_output)
    git_plans, git_result = _git_plans(plans, mappings, git)
    plans = plans + git_plans
    if any(plan.snapshot is None for plan in plans):
        _create_snapshot_files(
            plans,
            mappings,
            output,
            signing_key,
            strict=strict,
            json_output=json_output,
            trigger="requested" if incremental else "automatic",
            git_result=git_result,
        )
        return
    snapshots = [plan.snapshot for plan in plans if plan.snapshot is not None]
    if strict and any(snapshot.malformed_records for snapshot in snapshots):
        _abort_snapshot("malformed_records", json_output=json_output)
    try:
        write_snapshot_file(snapshots, output, signing_key)
    except (OSError, SnapshotFileError, SnapshotValidationError) as error:
        _abort_snapshot(
            getattr(error, "code", "snapshot_file_invalid"),
            json_output=json_output,
        )
    result: dict[str, Any] = {
        "providers": list(dict.fromkeys(_snapshot_label(item) for item in snapshots)),
        "snapshots": len(snapshots),
    }
    if git_result is not None:
        result["git_activity"] = git_result.summary()
    if json_output:
        typer.echo(json.dumps(result, sort_keys=True, separators=(",", ":")))
    else:
        typer.echo(f"Wrote {len(snapshots)} signed metadata snapshots.")
        if git_result is not None:
            typer.echo(_git_summary_line(git_result))


@snapshot_app.command("ingest")
def snapshot_ingest(
    input_paths: Annotated[
        list[Path],
        typer.Option(
            "--input",
            "-i",
            help=(
                "Signed snapshot file. Repeat for several files; a path written as "
                "numbered parts ingests all of its .part-NNNN files."
            ),
        ),
    ],
    verification_key: Annotated[
        Path, typer.Option(help="Trusted Ed25519 public key in PEM form.")
    ],
    database: Annotated[
        str,
        typer.Option(
            "--database",
            "-d",
            envvar="CLI_CONSUMPTION_DATABASE",
            help="SQLite path or SQLAlchemy PostgreSQL URL.",
        ),
    ] = "cli-consumption.sqlite",
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit a deterministic JSON result.")
    ] = False,
) -> None:
    """Verify and ingest authenticated offline snapshot files.

    Every file, and every numbered set they form, is verified before the database
    is opened, so a missing, altered, extra, or foreign part leaves it untouched.
    Files are then read again one at a time and only their verified bytes are
    ingested; a file changed in between stops the command, and a rerun is safe.
    Unchanged partial snapshots record no ingestion run, like ``collect`` batches.
    """
    from cli_consumption.snapshot_files import (
        SnapshotFileError,
        iter_verified_snapshots,
        snapshot_input_files,
        verify_snapshot_inputs,
    )

    try:
        files = [
            path
            for input_path in input_paths
            for path in snapshot_input_files(input_path)
        ]
        digests = verify_snapshot_inputs(files, verification_key)
    except (OSError, SnapshotFileError, SnapshotValidationError) as error:
        _abort_snapshot(
            getattr(error, "code", "snapshot_file_invalid"),
            json_output=json_output,
        )
    engine = _open_database(database)
    results: list[dict[str, object]] = []
    try:
        for snapshot in iter_verified_snapshots(files, verification_key, digests):
            result = ingest_snapshot(
                engine, snapshot, record_unchanged=not snapshot.partial
            )
            # Only counters are kept, so memory does not grow with the file set.
            results.append(
                {
                    "provider": snapshot.provider,
                    "run_id": result.run_id,
                    "received": result.received,
                    "written": result.written,
                    "skipped": result.skipped,
                    "malformed": snapshot.malformed_records,
                    "duplicates": snapshot.duplicate_conversations,
                }
            )
    except (OSError, SnapshotFileError, SnapshotValidationError) as error:
        _abort_snapshot(
            getattr(error, "code", "snapshot_file_invalid")
            if isinstance(error, SnapshotFileError)
            else "snapshot_file_invalid",
            json_output=json_output,
        )
    finally:
        engine.dispose()
    payload = {"ingestions": results}
    if json_output:
        typer.echo(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    else:
        typer.echo(f"Ingested {len(results)} verified metadata snapshots.")


def _abort_snapshot(code: str, *, json_output: bool) -> Never:
    safe_codes = {
        "invalid_snapshot",
        "local_collection_failed",
        "malformed_records",
        "provider_collection_failed",
        "provider_format_incompatible",
        "provider_limit_exceeded",
        "snapshot_dependency_missing",
        "snapshot_file_invalid",
        "snapshot_file_too_large",
        "snapshot_key_invalid",
        "snapshot_payload_too_large",
        "snapshot_signature_invalid",
    }
    bounded_code = code if code in safe_codes else "snapshot_file_invalid"
    if json_output:
        typer.echo(
            json.dumps(
                {"error": {"code": bounded_code}},
                sort_keys=True,
                separators=(",", ":"),
            )
        )
    else:
        if bounded_code == "snapshot_dependency_missing":
            typer.echo(
                "Snapshot files require optional dependencies; "
                "install cli-consumption[snapshots].",
                err=True,
            )
        else:
            typer.echo(f"Snapshot operation failed ({bounded_code}).", err=True)
    raise typer.Exit(code=2) from None


@app.command()
def sync(
    endpoint: Annotated[
        str,
        typer.Option(
            help="Collector base URL, for example https://usage.example.test."
        ),
    ],
    source: Annotated[
        list[str] | None,
        typer.Option("--source", "-s", help="[LABEL=]PROVIDER_HOME. Repeat as needed."),
    ] = None,
    provider: Annotated[
        str, typer.Option(help="CLI provider to collect, or 'all' to auto-detect.")
    ] = "codex",
    project: Annotated[
        list[str] | None,
        typer.Option("--project", help="NAME=PATH_PREFIX project mapping."),
    ] = None,
    token_env: Annotated[
        str,
        typer.Option(help="Environment variable containing the API bearer token."),
    ] = "CLI_CONSUMPTION_API_TOKEN",
    allow_insecure: Annotated[
        bool,
        typer.Option(
            "--allow-insecure",
            help="Allow plain HTTP to a non-loopback collector on a trusted network.",
        ),
    ] = False,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict",
            help="Refuse upload when any malformed provider record was skipped.",
        ),
    ] = False,
    incremental: Annotated[
        bool | None,
        typer.Option(
            "--incremental/--no-incremental",
            help=(
                "Force bounded, restart-safe batches for supported providers, or "
                "forbid the automatic switch to batches when a supported provider "
                "exceeds a collection limit that batches avoid."
            ),
            show_default="automatic",
        ),
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit a deterministic JSON result.")
    ] = False,
    git_repo: GitRepoOption = None,
    git_activity: GitActivityOption = False,
    git_days: GitDaysOption = 30,
    git_authors: GitAuthorsOption = _GitAuthors.MINE,
    git_identity: GitIdentityOption = _GitIdentity.OFF,
) -> None:
    """Collect locally and send metadata-only records to a central collector."""
    git = _git_settings(git_repo, git_activity, git_days, git_authors, git_identity)
    try:
        from cli_consumption.sync import SyncClient
    except ModuleNotFoundError:
        if json_output:
            _emit_sync_json(
                [],
                complete=False,
                error_code="sync_dependency_missing",
            )
            raise typer.Exit(code=2) from None
        raise typer.BadParameter(
            "sync requires optional dependencies; install cli-consumption[sync]"
        ) from None

    try:
        plans, mappings = _plan_collection(
            provider, source, project, mode=_collection_mode(incremental)
        )
    except CollectionFailure as error:
        if json_output:
            _emit_sync_json([], complete=False, error_code=error.code)
            raise typer.Exit(code=2) from None
        typer.echo(error.message, err=True)
        raise typer.Exit(code=2) from None
    except Exception:  # Provider errors are untrusted and stay generic for sync.
        if json_output:
            _emit_sync_json(
                [],
                complete=False,
                error_code="local_collection_failed",
            )
            raise typer.Exit(code=2) from None
        typer.echo("Local provider collection failed.", err=True)
        raise typer.Exit(code=2) from None
    git_plans, git_result = _git_plans(plans, mappings, git)
    plans = plans + git_plans
    if any(plan.snapshot is None for plan in plans):
        _sync_incrementally(
            plans,
            mappings,
            lambda: SyncClient(
                endpoint, os.environ.get(token_env), allow_insecure=allow_insecure
            ),
            strict=strict,
            json_output=json_output,
            trigger="requested" if incremental else "automatic",
            git_result=git_result,
        )
        return
    snapshots = [plan.snapshot for plan in plans if plan.snapshot is not None]
    if strict and any(snapshot.malformed_records for snapshot in snapshots):
        outcomes = [
            _sync_diagnostics(snapshot, status="refused") for snapshot in snapshots
        ]
        if json_output:
            _emit_sync_json(
                outcomes,
                complete=False,
                error_code="malformed_records",
            )
            raise typer.Exit(code=2) from None
        raise typer.BadParameter(
            "--strict refused snapshots containing malformed provider records"
        )

    token = os.environ.get(token_env)
    outcomes: list[dict[str, object]] = []
    failures = 0
    try:
        with SyncClient(endpoint, token, allow_insecure=allow_insecure) as sync_client:
            for snapshot in _bounded_git_parts(snapshots, sync_client):
                try:
                    result = sync_client.send_snapshot(snapshot)
                except Exception:  # Remote errors are untrusted and stay generic.
                    failures += 1
                    outcomes.append(
                        {
                            **_sync_diagnostics(snapshot, status="failed"),
                            "error": {"code": "remote_sync_failed"},
                        }
                    )
                    if not json_output:
                        typer.echo(
                            f"Remote ingestion {_snapshot_label(snapshot)} failed.",
                            err=True,
                        )
                    continue
                outcomes.append(
                    {
                        **_sync_diagnostics(snapshot, status="succeeded"),
                        "run_id": result["run_id"],
                        "received": result["received"],
                        "written": result["written"],
                        "skipped": result["skipped"],
                    }
                )
                if not json_output:
                    typer.echo(
                        f"Remote ingestion {_snapshot_label(snapshot)} "
                        f"{result['run_id']}: "
                        f"{result['written']} written, {result['skipped']} unchanged, "
                        f"{snapshot.malformed_records} malformed, "
                        f"{snapshot.duplicate_conversations} duplicates."
                    )
    except Exception:  # Endpoint and client errors are untrusted and stay generic.
        if json_output:
            _emit_sync_json(
                outcomes,
                complete=False,
                error_code="remote_sync_failed",
            )
            raise typer.Exit(code=2) from None
        typer.echo("Remote synchronization failed.", err=True)
        raise typer.Exit(code=2) from None

    complete = failures == 0
    if json_output:
        _emit_sync_json(outcomes, complete=complete, git_result=git_result)
    elif failures:
        succeeded = len(outcomes) - failures
        typer.echo(
            f"Synchronization partially completed: {succeeded} succeeded, "
            f"{failures} failed.",
            err=True,
        )
    if git_result is not None and not json_output:
        typer.echo(_git_summary_line(git_result))
    if not complete:
        raise typer.Exit(code=2)


@app.command("upload-db")
def upload_database(
    endpoint: Annotated[
        str,
        typer.Option(
            help="Collector base URL, for example https://usage.example.test."
        ),
    ],
    database: Annotated[
        str,
        typer.Option(
            "--database",
            "-d",
            envvar="CLI_CONSUMPTION_DATABASE",
            help="Existing local SQLite database created by collect.",
        ),
    ] = "cli-consumption.sqlite",
    since: Annotated[
        str | None,
        typer.Option(help="Include conversations overlapping this date or timestamp."),
    ] = None,
    until: Annotated[
        str | None,
        typer.Option(help="Exclude conversations at or after this date or timestamp."),
    ] = None,
    token_env: Annotated[
        str,
        typer.Option(help="Environment variable containing the API bearer token."),
    ] = "CLI_CONSUMPTION_API_TOKEN",
    allow_insecure: Annotated[
        bool,
        typer.Option(
            "--allow-insecure",
            help="Allow plain HTTP to a non-loopback collector on a trusted network.",
        ),
    ] = False,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict",
            help="Stop after the first failed provider instead of continuing.",
        ),
    ] = False,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit a deterministic JSON result.")
    ] = False,
) -> None:
    """Upload validated snapshots reconstructed from a local collection database."""
    try:
        from cli_consumption.sync import (
            IdempotencyUnsupportedError,
            SyncClient,
            snapshot_idempotency_key,
        )
    except ModuleNotFoundError:
        _abort_database_upload(
            [],
            code="upload_dependency_missing",
            json_output=json_output,
        )

    try:
        snapshots = extract_snapshots(database, since=since, until=until)
    except SnapshotExtractionError as error:
        _abort_database_upload([], code=error.code, json_output=json_output)
    except Exception:
        _abort_database_upload(
            [],
            code="database_unavailable",
            json_output=json_output,
        )

    if not snapshots:
        if json_output:
            _emit_database_upload_json([], complete=True)
        else:
            typer.echo("No matching snapshots to upload.")
        return

    token = os.environ.get(token_env)
    outcomes: list[dict[str, object]] = []
    ordered_snapshots = sorted(snapshots, key=lambda snapshot: snapshot.provider)
    try:
        with SyncClient(
            endpoint, token, allow_insecure=allow_insecure
        ) as upload_client:
            upload_client.require_idempotent_uploads()
            ordered_snapshots = _bounded_git_parts(ordered_snapshots, upload_client)
            for index, snapshot in enumerate(ordered_snapshots):
                try:
                    result = upload_client.send_snapshot(
                        snapshot,
                        idempotency_key=snapshot_idempotency_key(snapshot),
                    )
                except Exception:
                    outcomes.append(
                        {
                            "provider": _snapshot_label(snapshot),
                            "status": "failed",
                            "error": {"code": "remote_upload_failed"},
                        }
                    )
                    if not json_output:
                        typer.echo(
                            f"Database upload {_snapshot_label(snapshot)} failed.",
                            err=True,
                        )
                    if strict:
                        outcomes.extend(
                            {
                                "provider": _snapshot_label(remaining),
                                "status": "skipped",
                                "error": {"code": "strict_upload_stopped"},
                            }
                            for remaining in ordered_snapshots[index + 1 :]
                        )
                        break
                    continue
                outcomes.append(
                    {
                        "provider": _snapshot_label(snapshot),
                        "status": "succeeded",
                        "run_id": result["run_id"],
                        "received": result["received"],
                        "written": result["written"],
                        "skipped": result["skipped"],
                    }
                )
                if not json_output:
                    typer.echo(
                        f"Uploaded {_snapshot_label(snapshot)} {result['run_id']}: "
                        f"{result['written']} written, "
                        f"{result['skipped']} unchanged."
                    )
    except IdempotencyUnsupportedError:
        _abort_database_upload(
            outcomes,
            code="idempotency_unsupported",
            json_output=json_output,
        )
    except Exception:
        _abort_database_upload(
            outcomes,
            code="remote_upload_failed",
            json_output=json_output,
        )

    complete = all(outcome["status"] == "succeeded" for outcome in outcomes)
    if json_output:
        _emit_database_upload_json(outcomes, complete=complete)
    elif not complete:
        succeeded = sum(outcome["status"] == "succeeded" for outcome in outcomes)
        failed = sum(outcome["status"] == "failed" for outcome in outcomes)
        typer.echo(
            f"Database upload partially completed: {succeeded} succeeded, "
            f"{failed} failed.",
            err=True,
        )
    if not complete:
        raise typer.Exit(code=2)


def _sync_diagnostics(snapshot: Snapshot, *, status: str) -> dict[str, object]:
    """Return the bounded local diagnostics allowed in sync results."""
    return {
        "provider": _snapshot_label(snapshot),
        "status": status,
        "malformed": snapshot.malformed_records,
        "duplicates": snapshot.duplicate_conversations,
    }


def _emit_sync_json(
    outcomes: list[dict[str, object]],
    *,
    complete: bool,
    error_code: str | None = None,
    trigger: IncrementalTrigger | None = None,
    git_result: GitActivityResult | None = None,
) -> None:
    """Emit one deterministic sync result without external error details."""
    payload: dict[str, object] = {
        "complete": complete,
        "synchronizations": outcomes,
    }
    if git_result is not None:
        payload["git_activity"] = git_result.summary()
    if trigger is not None:
        payload["incremental"] = True
        payload["incremental_trigger"] = trigger
    if error_code is not None:
        payload["error"] = {"code": error_code}
    typer.echo(json.dumps(payload, sort_keys=True, separators=(",", ":")))


_DATABASE_UPLOAD_ERROR_CODES = frozenset(
    {
        "database_unavailable",
        "idempotency_unsupported",
        "incompatible_database",
        "invalid_database",
        "invalid_window",
        "remote_upload_failed",
        "snapshot_too_large",
        "upload_dependency_missing",
    }
)


def _abort_database_upload(
    outcomes: list[dict[str, object]],
    *,
    code: str,
    json_output: bool,
) -> Never:
    bounded_code = (
        code if code in _DATABASE_UPLOAD_ERROR_CODES else "database_unavailable"
    )
    if json_output:
        _emit_database_upload_json(
            outcomes,
            complete=False,
            error_code=bounded_code,
        )
    elif bounded_code == "upload_dependency_missing":
        typer.echo(
            "Database upload requires optional dependencies; "
            "install cli-consumption[sync].",
            err=True,
        )
    else:
        typer.echo(f"Database upload failed ({bounded_code}).", err=True)
    raise typer.Exit(code=2) from None


def _emit_database_upload_json(
    outcomes: list[dict[str, object]],
    *,
    complete: bool,
    error_code: str | None = None,
) -> None:
    payload: dict[str, object] = {
        "complete": complete,
        "uploads": outcomes,
    }
    if error_code is not None:
        payload["error"] = {"code": error_code}
    typer.echo(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def _emit_collection_json(
    error: CollectionFailure,
    *,
    ingestions: list[IncrementalIngestion] | None = None,
    trigger: IncrementalTrigger | None = None,
) -> None:
    """Emit one deterministic collection failure without provider error details."""
    payload: dict[str, object] = {
        "error": {"code": error.code, "provider": error.provider},
        "ingestions": ingestions or [],
    }
    if trigger is not None:
        payload["incremental"] = True
        payload["incremental_trigger"] = trigger
    typer.echo(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


def _abort_collection(
    error: CollectionFailure,
    *,
    json_output: bool,
    ingestions: list[IncrementalIngestion] | None = None,
    trigger: IncrementalTrigger | None = None,
) -> Never:
    if json_output:
        _emit_collection_json(error, ingestions=ingestions, trigger=trigger)
    else:
        completed = sum(item["batches"] for item in ingestions or [])
        suffix = (
            f" {completed} earlier incremental batch(es) were committed; rerun is safe."
            if trigger is not None and completed
            else ""
        )
        typer.echo(error.message + suffix, err=True)
    raise typer.Exit(code=2) from None


@app.command("export")
def export_command(
    database: Annotated[
        str,
        typer.Option("--database", "-d", envvar="CLI_CONSUMPTION_DATABASE"),
    ] = "cli-consumption.sqlite",
    output: Annotated[Path, typer.Option("--output", "-o")] = Path("reports"),
    dashboard: Annotated[bool, typer.Option("--dashboard/--no-dashboard")] = True,
    csv_exports: Annotated[
        bool,
        typer.Option(
            "--csv/--no-csv",
            help="Also write CSV tables with all rows of each selected conversation.",
        ),
    ] = False,
    share_safe: Annotated[
        bool,
        typer.Option(
            "--share-safe",
            help="Write a pseudonymized dashboard and reject detailed CSV exports.",
        ),
    ] = False,
    since: Annotated[
        str | None,
        typer.Option(
            help="Include conversations overlapping this UTC date or zoned timestamp.",
        ),
    ] = None,
    until: Annotated[
        str | None,
        typer.Option(
            help=(
                "Exclude conversations starting at/after this date or zoned timestamp."
            ),
        ),
    ] = None,
    pricing: Annotated[
        Path | None,
        typer.Option(
            "--pricing",
            help="Local price override file merged over the bundled prices.",
        ),
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit a deterministic JSON result.")
    ] = False,
) -> None:
    """Write a self-contained HTML dashboard and optional detailed CSV tables."""
    from cli_consumption.pricing import PricingError, load_pricing

    if share_safe and not dashboard:
        raise typer.BadParameter("--share-safe requires --dashboard")
    if share_safe and csv_exports:
        raise typer.BadParameter("--share-safe cannot be combined with --csv")
    if not dashboard and not csv_exports:
        raise typer.BadParameter("enable --dashboard or --csv")
    try:
        window = parse_export_window(since, until)
    except ValueError:
        raise typer.BadParameter(
            "invalid export window; use UTC dates or timezone-aware timestamps"
        ) from None
    if (
        share_safe
        and output.is_dir()
        and any(path.name != "dashboard.html" for path in output.iterdir())
    ):
        raise typer.BadParameter(
            "--share-safe output directory must be empty or contain only dashboard.html"
        )
    try:
        prices = load_pricing(pricing)
    except PricingError as error:
        _abort_report(error.code, json_output=json_output)
    engine = _open_database(database)
    try:
        initialize_database(engine)
        paths = (
            export_csv(engine, output, window=window, pricing=prices)
            if csv_exports
            else []
        )
        if dashboard:
            dashboard_path = output / "dashboard.html"
            try:
                generate_dashboard(
                    engine,
                    dashboard_path,
                    share_safe=share_safe,
                    window=window,
                    pricing=prices,
                )
            except DashboardLimitError:
                hint = "narrow the export with --since and/or --until"
                if json_output:
                    typer.echo(
                        json.dumps(
                            {
                                "error": {
                                    "code": "dashboard_limit_exceeded",
                                    "hint": hint,
                                }
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                    )
                else:
                    typer.echo(
                        f"Dashboard exceeds safe generation limits; {hint}.",
                        err=True,
                    )
                raise typer.Exit(code=2) from None
            paths.append(dashboard_path)
    finally:
        engine.dispose()
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "files": [path.name for path in paths],
                    "written": len(paths),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
    else:
        typer.echo(f"Wrote {len(paths)} files to {output.resolve()}")


@app.command("retention")
def retention_command(
    keep_days: Annotated[
        int,
        typer.Option(
            min=1,
            help="Keep normalized metadata from this many most recent days.",
        ),
    ],
    database: Annotated[
        str,
        typer.Option("--database", "-d", envvar="CLI_CONSUMPTION_DATABASE"),
    ] = "cli-consumption.sqlite",
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help="Apply the deletion. Without this flag, only preview counts.",
        ),
    ] = False,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit a deterministic JSON result.")
    ] = False,
) -> None:
    """Preview or delete normalized metadata older than a retention window."""
    cutoff = datetime.now(UTC) - timedelta(days=keep_days)
    engine = _open_database(database)
    try:
        result = retain_before(engine, cutoff, apply=apply)
    finally:
        engine.dispose()
    expired_quotas = result.statusline_quota_observations
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "applied": result.applied,
                    "cutoff": result.cutoff.isoformat(),
                    "conversations": result.conversations,
                    "subagents": result.subagents,
                    "ingestion_runs": result.ingestion_runs,
                    "git_commits": result.git_commits,
                    "statusline_quota_observations": expired_quotas,
                    "metric_intervals": result.metric_intervals,
                    "vendor_claude_code_days": result.vendor_claude_code_days,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
    else:
        mode = "Applied" if result.applied else "Preview"
        typer.echo(
            f"{mode} retention before {result.cutoff.isoformat()}: "
            f"{result.conversations} conversations, {result.subagents} subagents, "
            f"{result.ingestion_runs} ingestion runs, "
            f"{result.git_commits} git commits, "
            f"{expired_quotas} expired statusline quota observations, "
            f"{result.metric_intervals} metric intervals, "
            f"{result.vendor_claude_code_days} Claude Code vendor days."
        )


def _analytics_day(day: str | None) -> date:
    if day is None:
        return datetime.now(UTC).date() - timedelta(days=1)
    try:
        parsed = date.fromisoformat(day)
        if parsed.isoformat() == day:
            return parsed
    except ValueError:
        pass
    raise typer.BadParameter("Use a UTC date in YYYY-MM-DD format.", param_hint="--day")


@analytics_app.command("import")
def import_claude_code_analytics(
    day: Annotated[
        str | None, typer.Option(help="UTC day. Defaults to yesterday.")
    ] = None,
    database: Annotated[
        str, typer.Option("--database", "-d", envvar="CLI_CONSUMPTION_DATABASE")
    ] = "cli-consumption.sqlite",
    identity: Annotated[
        bool, typer.Option(help="Store HMAC-pseudonymized user emails.")
    ] = False,
    raw_identity: Annotated[
        bool, typer.Option(help="Store raw emails when --identity is enabled.")
    ] = False,
) -> None:
    """Fetch one complete day of Anthropic Console usage into the collector database."""
    import asyncio

    from cli_consumption.vendor_analytics import (
        VendorAnalyticsError,
        save_claude_code_day,
    )

    selected_day = _analytics_day(day)
    if raw_identity and not identity:
        raise typer.BadParameter("--raw-identity requires --identity.")
    try:
        from cli_consumption.adapters.claude_code_analytics import (
            AnalyticsImportError,
            fetch_daily_analytics,
        )
    except ModuleNotFoundError:
        raise typer.BadParameter("Install cli-consumption[sync] for imports.") from None

    try:
        report = asyncio.run(
            fetch_daily_analytics(
                selected_day,
                os.environ.get("ANTHROPIC_ADMIN_KEY", ""),
                identity_mode="raw" if raw_identity else "hmac" if identity else "off",
                identity_key=os.environ.get("CLI_CONSUMPTION_IDENTITY_KEY", ""),
            )
        )
        with _usage_database(database, json_output=False) as engine:
            initialize_database(engine)
            save_claude_code_day(engine, selected_day, report)
    except (AnalyticsImportError, VendorAnalyticsError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Imported Anthropic vendor data for {selected_day.isoformat()}.")


@analytics_app.command("show")
def show_claude_code_analytics(
    day: Annotated[
        str | None, typer.Option(help="UTC day. Defaults to yesterday.")
    ] = None,
    database: Annotated[
        str, typer.Option("--database", "-d", envvar="CLI_CONSUMPTION_DATABASE")
    ] = "cli-consumption.sqlite",
    include_identity: Annotated[
        bool, typer.Option(help="Include stored identities in this private report.")
    ] = False,
    share_safe: Annotated[
        bool, typer.Option(help="Omit identities even when --include-identity is set.")
    ] = False,
) -> None:
    """Read one day of Anthropic vendor data as JSON."""
    from cli_consumption.vendor_analytics import read_claude_code_day

    selected_day = _analytics_day(day)
    with _usage_database(database, json_output=True, require_existing=True) as engine:
        report = read_claude_code_day(
            engine, selected_day, include_identity=include_identity and not share_safe
        )
    typer.echo(json.dumps(report, sort_keys=True))


# Terminal usage reports -----------------------------------------------------

_REPORT_ERROR_MESSAGES = {
    "budget_file_invalid": "The budget file is not a valid version 1 configuration.",
    "budget_file_too_large": "The budget file exceeds the 64 KiB size limit.",
    "budget_file_unreadable": "The budget file is not a readable regular file.",
    "database_not_found": (
        "No usage database found. Run `cli-consumption quick` or "
        "`cli-consumption collect` first, or pass --database."
    ),
    "database_driver_missing": (
        "PostgreSQL support requires optional dependencies; "
        "install cli-consumption[postgres]."
    ),
    "database_unavailable": "The usage database is unavailable.",
    "database_url_unsupported": (
        "SQLite URI filenames are not supported by report; pass a path or "
        "sqlite:///<path> without uri parameters."
    ),
    "invalid_timezone": "Unknown timezone; use an IANA name such as Europe/Paris.",
    "pricing_currency_mismatch": (
        "The pricing override must use the bundled pricing currency."
    ),
    "pricing_file_invalid": (
        "The pricing override is not a valid cli-consumption/pricing-override file."
    ),
    "pricing_file_too_large": "The pricing override exceeds the 256 KiB size limit.",
    "pricing_file_unreadable": "The pricing override is not a readable regular file.",
    "invalid_window": (
        "Invalid report window; use dates or timezone-aware timestamps with "
        "--since earlier than --until."
    ),
    "unsupported_git_options": (
        "report git accepts --since, --until, --timezone, --project, --pricing, "
        "and --json only."
    ),
    "unknown_provider": "Unknown provider. Run `cli-consumption providers`.",
    "unsupported_blocks_options": (
        "Blocks supports --provider, --machine, --until, --timezone, and --json."
    ),
    "unsupported_insights_options": (
        "Insights does not support --by or --model; --route-from and --route-to "
        "must be given together."
    ),
    "invalid_route_model": "Invalid model name for --route-from or --route-to.",
    "invalid_route_share": "--route-share must be between 1 and 100.",
    "unsupported_route_options": (
        "--route-from, --route-to, and --route-share apply only to report insights."
    ),
}


class _ReportCommandView(StrEnum):
    DAILY = ReportView.DAILY.value
    WEEKLY = ReportView.WEEKLY.value
    MONTHLY = ReportView.MONTHLY.value
    SESSION = ReportView.SESSION.value
    BLOCKS = "blocks"
    INSIGHTS = "insights"
    GIT = "git"


@app.command("mcp")
def mcp_command(
    database: Annotated[
        str,
        typer.Option(
            "--database",
            "-d",
            envvar="CLI_CONSUMPTION_DATABASE",
            help="Path to an existing local SQLite usage database.",
        ),
    ] = "cli-consumption.sqlite",
    share_safe: Annotated[
        bool, typer.Option(help="Pseudonymize project, model, and tool labels.")
    ] = False,
) -> None:
    """Serve local usage aggregates over MCP stdio without collecting."""
    try:
        from cli_consumption.mcp_server import run_mcp
    except ModuleNotFoundError as error:
        if error.name != "mcp":
            raise
        typer.echo("Install cli-consumption[mcp] to enable this command.", err=True)
        raise typer.Exit(2) from None
    try:
        run_mcp(database, share_safe=share_safe)
    except Exception:  # Paths and SQLite errors can contain private values.
        typer.echo(
            "mcp_unavailable: expected a current local SQLite database.", err=True
        )
        raise typer.Exit(2) from None


@app.command("report")
def report_command(
    view: Annotated[
        _ReportCommandView,
        typer.Argument(
            help=(
                "Daily, ISO weekly, monthly, session, active quota blocks, usage "
                "insights, or the git activity correlation."
            ),
        ),
    ] = _ReportCommandView.DAILY,
    database: Annotated[
        str,
        typer.Option(
            "--database",
            "-d",
            envvar="CLI_CONSUMPTION_DATABASE",
            help="SQLite path or SQLAlchemy PostgreSQL URL.",
        ),
    ] = "cli-consumption.sqlite",
    since: Annotated[
        str | None,
        typer.Option(
            help="Window start: a date in --timezone or a zoned timestamp.",
        ),
    ] = None,
    until: Annotated[
        str | None,
        typer.Option(
            help="Exclusive window end: a date (included) or a zoned timestamp.",
        ),
    ] = None,
    provider: Annotated[
        list[str] | None,
        typer.Option("--provider", help="Only this provider or alias. Repeatable."),
    ] = None,
    project: Annotated[
        list[str] | None,
        typer.Option("--project", help="Only this project label. Repeatable."),
    ] = None,
    machine: Annotated[
        list[str] | None,
        typer.Option("--machine", help="Only this machine label. Repeatable."),
    ] = None,
    model: Annotated[
        list[str] | None,
        typer.Option("--model", help="Only calls of this model. Repeatable."),
    ] = None,
    timezone: Annotated[
        str,
        typer.Option(help="IANA timezone for periods and plain dates."),
    ] = "UTC",
    by: Annotated[
        Breakdown | None,
        typer.Option("--by", help="Break every row down by this dimension."),
    ] = None,
    share_safe: Annotated[
        bool,
        typer.Option(
            "--share-safe",
            help="Pseudonymize project, machine, and model labels.",
        ),
    ] = False,
    pricing: Annotated[
        Path | None,
        typer.Option(
            "--pricing",
            help="Local price override file merged over the bundled prices.",
        ),
    ] = None,
    route_from: Annotated[
        str | None,
        typer.Option(
            "--route-from",
            help="Insights only: model whose calls the routing what-if reprices.",
        ),
    ] = None,
    route_to: Annotated[
        str | None,
        typer.Option(
            "--route-to",
            help="Insights only: model whose list prices the what-if applies.",
        ),
    ] = None,
    route_share: Annotated[
        str | None,
        typer.Option(
            "--route-share",
            help="Insights only: percentage (1-100) of --route-from calls to reprice.",
        ),
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit the versioned JSON report.")
    ] = False,
) -> None:
    """Show token usage and estimated cost tables without collecting."""
    if view is _ReportCommandView.INSIGHTS:
        _report_insights(
            database=database,
            since=since,
            until=until,
            filters=(provider, project, machine, model),
            timezone=timezone,
            by=by,
            share_safe=share_safe,
            pricing=pricing,
            routing=(route_from, route_to, route_share),
            json_output=json_output,
        )
        return
    if route_from is not None or route_to is not None or route_share is not None:
        _abort_report("unsupported_route_options", json_output=json_output)
    if view is _ReportCommandView.BLOCKS:
        from cli_consumption.block_report import aggregate_blocks, render_blocks
        from cli_consumption.usage_report import resolve_timezone

        if since is not None or project or model or by or share_safe or pricing:
            _abort_report("unsupported_blocks_options", json_output=json_output)
        try:
            as_of = parse_report_window(None, until, timezone).until
            filters = report_filters(providers=provider or (), machines=machine or ())
            zone = resolve_timezone(timezone)
        except UsageQueryError as error:
            _abort_report(error.code, json_output=json_output)
        with _usage_database(
            database, json_output=json_output, require_existing=True
        ) as engine:
            blocks = aggregate_blocks(engine, filters, as_of=as_of)
        typer.echo(
            json.dumps(blocks, sort_keys=True, separators=(",", ":"))
            if json_output
            else render_blocks(blocks, zone)
        )
        return

    from cli_consumption.pricing import PricingError, load_pricing

    git_view = view is _ReportCommandView.GIT
    if git_view and (provider or machine or model or by or share_safe):
        _abort_report("unsupported_git_options", json_output=json_output)
    try:
        prices = load_pricing(pricing)
    except PricingError as error:
        _abort_report(error.code, json_output=json_output)
    try:
        query = UsageQuery(
            view=ReportView.DAILY if git_view else ReportView(view.value),
            window=parse_report_window(since, until, timezone),
            filters=report_filters(
                providers=provider or (),
                machines=machine or (),
                projects=project or (),
                models=model or (),
            ),
            timezone=timezone,
            breakdown=by,
            share_safe=share_safe,
            pricing=prices,
        )
    except UsageQueryError as error:
        _abort_report(error.code, json_output=json_output)
    if git_view:
        from cli_consumption.git_report import aggregate_git_activity, render_git_report

        with _usage_database(
            database, json_output=json_output, require_existing=True
        ) as engine:
            git_report = aggregate_git_activity(engine, query)
        typer.echo(
            json.dumps(git_report.to_dict(), sort_keys=True, separators=(",", ":"))
            if json_output
            else render_git_report(git_report),
            nl=json_output,
        )
        return
    with _usage_database(
        database,
        json_output=json_output,
        require_existing=True,
        share_safe=share_safe,
    ) as engine:
        report = aggregate_usage(engine, query)
    _emit_usage_report(report, json_output=json_output)


def _route_share(value: str) -> int | None:
    if not value.isascii() or not value.isdigit() or len(value) > 3:
        return None
    share = int(value)
    return share if 1 <= share <= 100 else None


def _report_insights(
    *,
    database: str,
    since: str | None,
    until: str | None,
    filters: tuple[list[str] | None, ...],
    timezone: str,
    by: Breakdown | None,
    share_safe: bool,
    pricing: Path | None,
    routing: tuple[str | None, str | None, str | None],
    json_output: bool,
) -> None:
    """Run ``report insights``; every failure maps to a fixed, non-echoing code."""
    import sys
    from decimal import Decimal

    from cli_consumption.insights_report import (
        InsightsQuery,
        RoutingQuery,
        aggregate_insights,
        render_insights,
    )
    from cli_consumption.pricing import PricingError, load_pricing
    from cli_consumption.terminal_report import color_enabled, terminal_width

    provider, project, machine, model = filters
    route_from, route_to, route_share = routing
    if (
        by is not None
        or model
        or (route_from is None) != (route_to is None)
        or (route_share is not None and route_from is None)
    ):
        _abort_report("unsupported_insights_options", json_output=json_output)
    # Parsed here rather than by Typer so a rejected value is never echoed.
    share = 100 if route_share is None else _route_share(route_share)
    if share is None:
        _abort_report("invalid_route_share", json_output=json_output)
    try:
        prices = load_pricing(pricing)
    except PricingError as error:
        _abort_report(error.code, json_output=json_output)
    try:
        query = InsightsQuery(
            window=parse_report_window(since, until, timezone),
            filters=report_filters(
                providers=provider or (),
                machines=machine or (),
                projects=project or (),
            ),
            share_safe=share_safe,
            pricing=prices,
            routing=(
                None
                if route_from is None or route_to is None
                else RoutingQuery(route_from, route_to, Decimal(share) / Decimal(100))
            ),
        )
    except UsageQueryError as error:
        _abort_report(error.code, json_output=json_output)
    with _usage_database(
        database,
        json_output=json_output,
        require_existing=True,
        share_safe=share_safe,
    ) as engine:
        report = aggregate_insights(engine, query)
    if json_output:
        typer.echo(json.dumps(report.to_dict(), sort_keys=True, separators=(",", ":")))
        return
    typer.echo(
        render_insights(
            report, width=terminal_width(), color=color_enabled(sys.stdout)
        ),
        nl=False,
    )


budget_app = typer.Typer(help="Check local usage budgets.", no_args_is_help=True)
app.add_typer(budget_app, name="budget")


@budget_app.command("check")
def budget_check_command(
    config: Annotated[Path, typer.Option("--config", help="Local budget file.")] = Path(
        "budgets.json"
    ),
    database: Annotated[
        str, typer.Option("--database", "-d", envvar="CLI_CONSUMPTION_DATABASE")
    ] = "cli-consumption.sqlite",
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit the versioned JSON result.")
    ] = False,
    share_safe: Annotated[
        bool, typer.Option("--share-safe", help="Show only the overall status.")
    ] = False,
) -> None:
    """Check current calendar-period budgets using the existing usage database."""
    from cli_consumption.budget import check_budgets, load_budgets, render_budgets

    try:
        budgets = load_budgets(config)
    except UsageQueryError as error:
        _abort_report(error.code, json_output=json_output)
    with _usage_database(
        database, json_output=json_output, require_existing=True
    ) as engine:
        status, report = check_budgets(engine, budgets, share_safe=share_safe)
    typer.echo(
        json.dumps(report, sort_keys=True, separators=(",", ":"))
        if json_output
        else render_budgets(report)
    )
    raise typer.Exit(status.exit_code)


@app.command("quick")
def quick_command(
    database: Annotated[
        str,
        typer.Option(
            "--database",
            "-d",
            envvar="CLI_CONSUMPTION_DATABASE",
            help="SQLite path or SQLAlchemy PostgreSQL URL.",
        ),
    ] = "cli-consumption.sqlite",
    timezone: Annotated[
        str,
        typer.Option(help="IANA timezone for daily periods."),
    ] = "UTC",
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit collection results and the JSON report."),
    ] = False,
) -> None:
    """Collect every detected provider, then show the daily usage report."""
    try:
        resolve_timezone(timezone)
    except UsageQueryError as error:
        _abort_report(error.code, json_output=json_output)
    try:
        inputs, mappings = _collection_inputs("all", None, None, warn_unavailable=True)
    except typer.BadParameter:
        inputs, mappings = [], []
    summaries: dict[str, IncrementalIngestion] = {}
    batched: set[str] = set()
    failures: list[CollectionFailure] = []
    with _usage_database(database, json_output=json_output) as engine:
        batches = 0
        for spec, sources in inputs:
            # Each provider is planned and ingested like `collect --provider all`,
            # switching to bounded batches on an aggregate overrun, but one
            # provider's failure never stops the others.
            try:
                plan = _plan_provider(spec, sources, mappings, mode="automatic")
                if plan.batched:
                    batched.add(spec.name)
                for batch in _iter_planned_batches([plan], mappings):
                    batches += 1
                    if batches > MAX_INCREMENTAL_BATCHES:
                        raise CollectionFailure(
                            spec.name,
                            "provider_limit_exceeded",
                            f"Provider {spec.name!r} data exceeds collection "
                            "safety limits.",
                        )
                    _ingest_batch(engine, batch, summaries, batched)
            except CollectionFailure as error:
                failures.append(error)
        report = aggregate_usage(engine, UsageQuery(timezone=timezone))
    ingestions = list(summaries.values())
    if json_output:
        payload = {
            "collection": {
                "incremental": bool(batched),
                "ingestions": ingestions,
                "failures": [
                    {"provider": failure.provider, "code": failure.code}
                    for failure in failures
                ],
            },
            "report": report.to_dict(),
        }
        typer.echo(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    else:
        if not inputs:
            typer.echo("No supported provider data detected.", err=True)
        if batched:
            typer.echo(
                "Collection limits exceeded; collected in bounded batches: "
                + ", ".join(sorted(batched))
                + ".",
                err=True,
            )
        for item in ingestions:
            batches_note = (
                f" in {item['batches']} bounded batches" if item["batched"] else ""
            )
            typer.echo(
                f"Collected {item['provider']}{batches_note}: {item['written']} "
                f"written, {item['skipped']} unchanged, {item['malformed']} "
                "malformed skipped.",
                err=True,
            )
        for failure in failures:
            committed = summaries.get(failure.provider)
            suffix = (
                f" {committed['batches']} earlier batch(es) were committed; "
                "rerun is safe."
                if committed is not None and committed["batched"]
                else ""
            )
            typer.echo(failure.message + suffix, err=True)
        _emit_usage_report(report, json_output=False)
    if failures:
        raise typer.Exit(code=2)


@app.command(
    "statusline",
    context_settings={
        "allow_extra_args": True,
        "ignore_unknown_options": True,
        "help_option_names": [],
    },
    add_help_option=False,
)
def statusline_command(ctx: typer.Context) -> None:
    """Print a Claude Code status line from stdin JSON (see --help)."""
    # The console entry point dispatches this command before importing Typer; this
    # registration lists it in the help and serves programmatic invocations.
    from cli_consumption.statusline import main as statusline

    raise typer.Exit(code=statusline(ctx.args))


class _UnsupportedDatabaseUrl(Exception):
    """A SQLite URI filename, which ``report`` refuses."""


def _existing_sqlite_file(database: str) -> str | None:
    """Return the SQLite file ``report`` opens without creating, ``None`` otherwise.

    SQLite URI filenames (a ``uri`` parameter or a ``file:`` name) are refused:
    their resolution differs between URL parsers and SQLite.
    """
    if "://" not in database:
        return str(Path(database).expanduser())
    from sqlalchemy.engine import make_url

    url = make_url(database)
    if url.get_backend_name() != "sqlite":
        return None
    name = url.database or ""
    if "uri" in url.query or name.startswith("file:"):
        raise _UnsupportedDatabaseUrl
    return name if name not in {"", ":memory:"} else None


@contextmanager
def _usage_database(
    database: str,
    *,
    json_output: bool,
    require_existing: bool = False,
    share_safe: bool = False,
) -> Iterator[Engine]:
    """Open, use, and dispose a database behind a fixed-code error boundary.

    Path expansion, engine construction, migrations, ingestion, and aggregation
    failures can carry URLs, paths, SQL statements, and bound parameters in their
    text, so they are reduced to fixed codes and never printed.
    ``require_existing`` opens a local SQLite file without ever creating it.
    ``share_safe`` only words the message of an exceeded selection limit.
    """
    import sqlite3

    from sqlalchemy.exc import SQLAlchemyError

    from cli_consumption.schema import SchemaCompatibilityError

    database_errors = (SQLAlchemyError, SchemaCompatibilityError, OSError, ValueError)
    try:
        # An unknown ``~user`` home raises RuntimeError naming the local path.
        existing = _existing_sqlite_file(database) if require_existing else None
    except _UnsupportedDatabaseUrl:
        _abort_report("database_url_unsupported", json_output=json_output)
    except Exception:  # any failure text may carry the URL or path
        _abort_report("database_unavailable", json_output=json_output)
    try:
        engine = create_database_engine(database, existing_sqlite_file=existing)
    except (MissingOptionalDependencyError, ImportError):
        _abort_report("database_driver_missing", json_output=json_output)
    except Exception:  # any failure text may carry the URL or path
        _abort_report("database_unavailable", json_output=json_output)
    try:
        # Connect once here so a missing file and malformed driver arguments
        # fail behind fixed codes.
        engine.connect().close()
    except Exception as error:  # any failure text may carry the URL or path
        engine.dispose()
        cause = getattr(error, "orig", None)
        if (
            existing is not None
            and isinstance(cause, sqlite3.OperationalError)
            and cause.sqlite_errorcode == sqlite3.SQLITE_CANTOPEN
        ):
            _abort_report("database_not_found", json_output=json_output)
        _abort_report("database_unavailable", json_output=json_output)
    try:
        yield engine
    except DashboardLimitError as error:
        _abort_report_limit(error, share_safe=share_safe, json_output=json_output)
    except database_errors:
        _abort_report("database_unavailable", json_output=json_output)
    finally:
        engine.dispose()


def _emit_usage_report(report: UsageReport, *, json_output: bool) -> None:
    import sys

    from cli_consumption.terminal_report import (
        color_enabled,
        render_report,
        terminal_width,
    )

    if json_output:
        typer.echo(json.dumps(report.to_dict(), sort_keys=True, separators=(",", ":")))
        return
    typer.echo(
        render_report(report, width=terminal_width(), color=color_enabled(sys.stdout)),
        nl=False,
    )


_REPORT_LIMIT_HINT = "narrow the report with --since and/or --until"
# The fixed limit name and description of each bounded-selection failure.
_REPORT_LIMITS = {
    "dashboard_record_limit_exceeded": (
        "records",
        f"the {MAX_DASHBOARD_RECORDS:,}-record selection limit",
    ),
    "dashboard_estimated_size_limit_exceeded": (
        "selected_bytes",
        f"the {MAX_DASHBOARD_ESTIMATED_BYTES // (1024 * 1024)} MiB "
        "selected-value limit",
    ),
    "dashboard_index_limit_exceeded": (
        "index_bytes",
        f"the {MAX_DASHBOARD_INDEX_BYTES // (1024 * 1024)} MiB identifier "
        "and label index limit",
    ),
}


def _abort_report_limit(
    error: DashboardLimitError, *, share_safe: bool, json_output: bool
) -> Never:
    """Name the bounded-selection limit a report exceeded, never its records."""
    reason = error.args[0] if error.args else None
    limit, description = _REPORT_LIMITS.get(
        reason if isinstance(reason, str) else "", ("other", "a safe report limit")
    )
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "error": {
                        "code": "report_limit_exceeded",
                        "hint": _REPORT_LIMIT_HINT,
                        "limit": limit,
                    }
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
    else:
        subject = (
            "The share-safe report selection" if share_safe else "The report selection"
        )
        typer.echo(f"{subject} exceeds {description}; {_REPORT_LIMIT_HINT}.", err=True)
    raise typer.Exit(code=2)


def _abort_report(code: str, *, json_output: bool) -> Never:
    if json_output:
        typer.echo(
            json.dumps({"error": {"code": code}}, sort_keys=True, separators=(",", ":"))
        )
    else:
        typer.echo(_REPORT_ERROR_MESSAGES[code], err=True)
    raise typer.Exit(code=2)


@dataclass(frozen=True, slots=True)
class _MetricsClientTokens:
    tokens: dict[str, str]
    env_names: frozenset[str]


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")


def _metrics_client_tokens(
    specs: list[str], label_pattern: re.Pattern[str], other_tokens: set[str | None]
) -> _MetricsClientTokens:
    """Resolve ``LABEL=ENV_VAR`` specs without echoing values in errors."""
    pairs = [spec.partition("=") for spec in specs]
    if any(
        not separator
        or label_pattern.fullmatch(label) is None
        or _ENV_NAME.fullmatch(env_name) is None
        for label, separator, env_name in pairs
    ):
        raise typer.BadParameter(
            "--metrics-client must be LABEL=ENV_VAR with a lowercase label of "
            "at most 32 characters and an environment variable name."
        )
    # Check before any message quotes a label, which could be a mistyped token.
    configured = other_tokens | {os.environ.get(name) for *_, name in pairs}
    if any(label in configured for label, *_ in pairs):
        raise typer.BadParameter("--metrics-client labels must differ from tokens.")
    tokens: dict[str, str] = {}
    env_names: set[str] = set()
    for label, _, env_name in pairs:
        if label in tokens or env_name in env_names:
            raise typer.BadParameter(
                f"--metrics-client {label!r} repeats a label or environment variable."
            )
        value = os.environ.get(env_name)
        if not value:
            raise typer.BadParameter(
                f"--metrics-client {label!r} names an unset or empty environment "
                "variable."
            )
        tokens[label] = value
        env_names.add(env_name)
    return _MetricsClientTokens(tokens, frozenset(env_names))


@app.command()
def serve(
    database: Annotated[
        str,
        typer.Option("--database", "-d", envvar="CLI_CONSUMPTION_DATABASE"),
    ] = "cli-consumption.sqlite",
    host: Annotated[str, typer.Option()] = "127.0.0.1",
    port: Annotated[int, typer.Option()] = 8765,
    token_env: Annotated[
        str,
        typer.Option(
            help="Environment variable containing the ingestion bearer token."
        ),
    ] = "CLI_CONSUMPTION_API_TOKEN",
    read_token_env: Annotated[
        str,
        typer.Option(
            help="Environment variable containing the reporting read bearer token."
        ),
    ] = "CLI_CONSUMPTION_READ_TOKEN",
    export_token_env: Annotated[
        str,
        typer.Option(
            help="Environment variable containing the reporting export bearer token."
        ),
    ] = "CLI_CONSUMPTION_EXPORT_TOKEN",
    layout_token_env: Annotated[
        str,
        typer.Option(
            help="Environment variable containing the dashboard layout mutation token."
        ),
    ] = "CLI_CONSUMPTION_LAYOUT_TOKEN",
    metrics_token_env: Annotated[
        str,
        typer.Option(
            help="Environment variable containing the OTLP metrics bearer token."
        ),
    ] = "CLI_CONSUMPTION_METRICS_TOKEN",
    metrics_client: Annotated[
        list[str] | None,
        typer.Option(
            "--metrics-client",
            envvar="CLI_CONSUMPTION_METRICS_CLIENTS",
            help=(
                "Additional OTLP metrics client as LABEL=ENV_VAR, where ENV_VAR "
                "holds its bearer token. Repeat for each client."
            ),
        ),
    ] = None,
    otlp_identity: Annotated[
        str,
        typer.Option(help="OTLP identity storage: off (default), hmac, or raw."),
    ] = "off",
    budgets_config: Annotated[
        Path | None,
        typer.Option(
            "--budgets-config", help="Publish a summary from this operator budget file."
        ),
    ] = None,
    front: Annotated[
        bool,
        typer.Option(help="Also run the bundled persistent Next.js dashboard."),
    ] = False,
    front_host: Annotated[
        str,
        typer.Option(help="Loopback address for the bundled dashboard."),
    ] = "127.0.0.1",
    front_port: Annotated[
        int,
        typer.Option(help="Port for the bundled dashboard."),
    ] = 3000,
    front_password_env: Annotated[
        str,
        typer.Option(
            help="Environment variable containing the dashboard login password."
        ),
    ] = "CLI_CONSUMPTION_DASHBOARD_PASSWORD",
) -> None:
    """Run the central HTTP collector and optionally its dashboard."""
    try:
        import uvicorn

        from cli_consumption.api import METRICS_CLIENT_LABEL, create_app
    except ModuleNotFoundError:
        raise typer.BadParameter(
            "serve requires FastAPI and Uvicorn; reinstall cli-consumption"
        ) from None

    if front and front_host not in {"127.0.0.1", "localhost", "::1"}:
        raise typer.BadParameter("--front-host must be a loopback address.")
    if front and port == front_port:
        raise typer.BadParameter("--port and --front-port must be different.")
    if not 1 <= port <= 65535 or not 1 <= front_port <= 65535:
        raise typer.BadParameter("Server ports must be between 1 and 65535.")

    token = os.environ.get(token_env)
    read_token = os.environ.get(read_token_env)
    export_token = os.environ.get(export_token_env)
    layout_token = os.environ.get(layout_token_env) or None
    metrics_clients = _metrics_client_tokens(
        metrics_client or [],
        METRICS_CLIENT_LABEL,
        {
            token,
            read_token,
            export_token,
            layout_token,
            os.environ.get(metrics_token_env),
        },
    )
    if metrics_token_env in metrics_clients.env_names:
        # Removing such a client would silently re-enable its token as default.
        raise typer.BadParameter(
            "--metrics-client cannot use the single metrics token variable."
        )
    metrics_token = os.environ.get(metrics_token_env)
    if any(value == "" for value in (token, read_token, export_token, metrics_token)):
        raise typer.BadParameter(
            "Configured token environment variables must be non-empty."
        )
    metrics_enabled = metrics_token is not None or bool(metrics_clients.tokens)
    if otlp_identity not in {"off", "hmac", "raw"}:
        raise typer.BadParameter("--otlp-identity must be off, hmac, or raw.")
    if otlp_identity != "off" and not metrics_enabled:
        raise typer.BadParameter("--otlp-identity requires a configured metrics token.")
    identity_key = None
    if otlp_identity == "hmac":
        identity_key = os.environ.get("CLI_CONSUMPTION_IDENTITY_KEY", "")
        if len(identity_key.encode()) < 32:
            raise typer.BadParameter(
                "--otlp-identity hmac requires CLI_CONSUMPTION_IDENTITY_KEY "
                "with at least 32 bytes."
            )
    if front:
        read_token = read_token or secrets.token_urlsafe(32)
        export_token = export_token or secrets.token_urlsafe(32)
        layout_token = layout_token or secrets.token_urlsafe(32)
    if (
        token is None
        and read_token is None
        and export_token is None
        and layout_token is None
        and not metrics_enabled
        and host not in {"127.0.0.1", "localhost", "::1"}
    ):
        raise typer.BadParameter(
            "Set at least one configured token environment variable before exposing "
            "the service beyond localhost."
        )
    if (
        token is None
        and read_token is None
        and export_token is None
        and layout_token is None
        and not metrics_enabled
    ):
        typer.echo(
            "Warning: service authentication is disabled on localhost.", err=True
        )
    budgets = None
    if budgets_config is not None:
        from cli_consumption.budget import load_budgets

        try:
            budgets = load_budgets(budgets_config, collector=True)
        except UsageQueryError:
            raise typer.BadParameter(
                "budget_config_invalid", param_hint="--budgets-config"
            ) from None
        if read_token is None and export_token is None:
            typer.echo("Warning: budget_summary_requires_read_token", err=True)
    engine = _open_database(database)
    try:
        if metrics_enabled:
            try:
                application = create_app(
                    engine,
                    token,
                    read_token=read_token,
                    export_token=export_token,
                    layout_token=layout_token,
                    metrics_token=metrics_token,
                    metrics_clients=metrics_clients.tokens,
                    metrics_identity=otlp_identity,
                    identity_key=identity_key,
                    budgets=budgets,
                )
            except MissingOptionalDependencyError as error:
                raise typer.BadParameter(str(error)) from None
            except ValueError as error:
                # Messages name only non-secret labels.
                raise typer.BadParameter(str(error)) from None
        else:
            application = create_app(
                engine,
                token,
                read_token=read_token,
                export_token=export_token,
                layout_token=layout_token,
                budgets=budgets,
            )
        if not front:
            uvicorn.run(application, host=host, port=port, access_log=False)
            return
        _serve_with_frontend(
            uvicorn,
            application,
            host=host,
            port=port,
            front_host=front_host,
            front_port=front_port,
            front_password_env=front_password_env,
            read_token=cast(str, read_token),
            export_token=cast(str, export_token),
            layout_token=cast(str, layout_token),
        )
    finally:
        engine.dispose()


def _serve_with_frontend(
    uvicorn: ModuleType,
    application: object,
    *,
    host: str,
    port: int,
    front_host: str,
    front_port: int,
    front_password_env: str,
    read_token: str,
    export_token: str,
    layout_token: str,
) -> None:
    from cli_consumption.frontend import (
        FrontendRuntimeError,
        find_node_runtime,
        frontend_environment,
        materialize_frontend_runtime,
        start_frontend,
        stop_frontend,
    )

    password = os.environ.get(front_password_env)
    if password is None:
        password = typer.prompt("Dashboard password", hide_input=True)
    if len(password) < 12:
        raise typer.BadParameter(
            f"{front_password_env} must contain at least 12 characters."
        )
    session_secret = os.environ.get("CLI_CONSUMPTION_SESSION_SECRET")
    if session_secret is not None and len(session_secret.encode("utf-8")) < 32:
        raise typer.BadParameter(
            "CLI_CONSUMPTION_SESSION_SECRET must contain at least 32 bytes."
        )
    session_secret = session_secret or secrets.token_urlsafe(32)
    api_host = {
        "0.0.0.0": "127.0.0.1",  # noqa: S104 - converts an explicit bind address
        "::": "::1",
    }.get(host, host)
    api_origin = _http_origin(api_host, port)
    front_origin = _http_origin(front_host, front_port)

    try:
        node = find_node_runtime()
        environment = frontend_environment(
            api_url=api_origin,
            origin=front_origin,
            host=front_host,
            port=front_port,
            password=password,
            read_token=read_token,
            export_token=export_token,
            layout_token=layout_token,
            session_secret=session_secret,
        )
        with materialize_frontend_runtime() as runtime:
            frontend = start_frontend(node, runtime, environment)
            typer.echo(f"Dashboard: {front_origin}")
            _supervise_servers(
                uvicorn,
                application,
                frontend,
                host=host,
                port=port,
                stop_frontend=stop_frontend,
            )
    except FrontendRuntimeError as error:
        messages = {
            "frontend_node_missing": "serve --front requires Node.js 20.9 or newer.",
            "frontend_node_invalid": "The Node.js runtime could not be validated.",
            "frontend_node_unsupported": (
                "serve --front requires Node.js 20.9 or newer."
            ),
            "frontend_runtime_missing": "The bundled dashboard runtime is missing.",
            "frontend_runtime_invalid": "The bundled dashboard runtime is invalid.",
            "frontend_start_failed": "The bundled dashboard could not be started.",
            "frontend_stop_failed": "The bundled dashboard could not be stopped.",
        }
        typer.echo(f"Error: {messages[str(error)]}", err=True)
        raise typer.Exit(1) from None


def _supervise_servers(
    uvicorn: ModuleType,
    application: object,
    frontend: subprocess.Popen[bytes],
    *,
    host: str,
    port: int,
    stop_frontend: Callable[[subprocess.Popen[bytes]], None],
) -> None:
    server = uvicorn.Server(
        uvicorn.Config(application, host=host, port=port, access_log=False)
    )
    failures: list[BaseException] = []

    def run_backend() -> None:
        try:
            server.run()
        except BaseException as error:
            failures.append(error)

    backend = threading.Thread(target=run_backend, name="cli-consumption-api")
    backend.start()
    frontend_failed = False
    try:
        while backend.is_alive() and frontend.poll() is None:
            backend.join(timeout=0.1)
        frontend_failed = frontend.poll() is not None and backend.is_alive()
    except KeyboardInterrupt:
        pass
    finally:
        server.should_exit = True
        stop_frontend(frontend)
        backend.join(timeout=10)
    if backend.is_alive() or failures:
        typer.echo("Error: The API server stopped unexpectedly.", err=True)
        raise typer.Exit(1)
    if frontend_failed:
        typer.echo("Error: The dashboard server stopped unexpectedly.", err=True)
        raise typer.Exit(1)


def _http_origin(host: str, port: int) -> str:
    rendered_host = f"[{host}]" if ":" in host else host
    return f"http://{rendered_host}:{port}"


def _collect_incrementally(
    plans: list[_PlannedCollection],
    mappings: list[tuple[str, str]],
    database: str,
    *,
    strict: bool,
    json_output: bool,
    trigger: IncrementalTrigger,
    git_result: GitActivityResult | None = None,
) -> None:
    summaries: dict[str, IncrementalIngestion] = {}
    batched = {plan.spec.name for plan in plans if plan.batched}

    failure: CollectionFailure | None = None
    try:
        with _provider_batches(plans, mappings, strict=strict) as streams:
            engine = _open_database(database)
            try:
                for _plan, batches in streams:
                    for batch in batches:
                        _ingest_batch(engine, batch, summaries, batched)
            finally:
                engine.dispose()
    except CollectionFailure as error:
        failure = error

    outcomes = list(summaries.values())
    if failure is not None:
        _abort_collection(
            failure,
            json_output=json_output,
            ingestions=outcomes,
            trigger=trigger,
        )
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "incremental": True,
                    "incremental_trigger": trigger,
                    "ingestions": outcomes,
                    **(
                        {"git_activity": git_result.summary()}
                        if git_result is not None
                        else {}
                    ),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return
    if trigger == "automatic":
        typer.echo(
            "Collection limits exceeded; collected in bounded batches: "
            + ", ".join(sorted(batched))
            + "."
        )
    for summary in outcomes:
        if trigger == "automatic" and not summary["batched"]:
            typer.echo(
                f"Ingestion {summary['provider']}: "
                f"{summary['written']} written, {summary['skipped']} unchanged, "
                f"{summary['malformed']} malformed skipped."
            )
            continue
        typer.echo(
            f"Incremental ingestion {summary['provider']}: "
            f"{summary['batches']} batches, {summary['written']} written, "
            f"{summary['skipped']} unchanged, "
            f"{summary['malformed']} malformed skipped"
            + _oversized_note(summary["oversized"])
            + "."
        )
    if git_result is not None:
        typer.echo(_git_summary_line(git_result))


def _oversized_note(oversized: int) -> str:
    return f", {oversized} oversized file group(s) skipped" if oversized else ""


@contextmanager
def _provider_batches(
    plans: list[_PlannedCollection],
    mappings: list[tuple[str, str]],
    *,
    strict: bool,
) -> Iterator[BatchStreams]:
    """Yield one lazily collected batch stream per planned provider.

    Non-strict streams collect each batch only when it is consumed, so every
    consumer can commit or send batches independently and abandon a provider. Strict
    mode first validates every batch of every provider into private, bounded
    metadata staging and raises ``CollectionFailure`` before yielding anything when
    a batch holds malformed records or skipped an oversized file.
    """
    counter = _BatchCounter()
    if not strict:
        yield [
            (plan, _iter_planned_batches([plan], mappings, counter)) for plan in plans
        ]
        return
    with tempfile.TemporaryDirectory(prefix="cli-consumption-") as staging:
        staged = _stage_batches(plans, mappings, Path(staging), counter)
        yield [
            (plan, _load_staged_batches(paths))
            for plan, paths in zip(plans, staged, strict=True)
        ]


def _stage_batches(
    plans: list[_PlannedCollection],
    mappings: list[tuple[str, str]],
    staging: Path,
    counter: _BatchCounter,
) -> list[list[Path]]:
    staged: list[list[Path]] = []
    staged_bytes = 0
    index = 0
    for plan in plans:
        provider = plan.spec.name
        paths: list[Path] = []
        staged.append(paths)
        try:
            for batch in _iter_planned_batches([plan], mappings, counter):
                snapshot = batch.snapshot
                if snapshot.malformed_records:
                    raise CollectionFailure(
                        provider,
                        "malformed_records",
                        "--strict refused incremental snapshots containing "
                        "malformed provider records.",
                    )
                if batch.oversized_groups:
                    raise ProviderDataLimitError("provider_file_too_large")
                validated = validate_snapshot(snapshot)
                path = staging / f"{index:08d}.json"
                index += 1
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    writer = _BoundedStagingWriter(handle, staged_bytes)
                    json.dump(
                        {
                            "snapshot": validated.to_dict(),
                            "authoritative_subagent_scopes": (
                                sorted(batch.authoritative_subagent_scopes)
                                if batch.authoritative_subagent_scopes is not None
                                else None
                            ),
                        },
                        writer,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    staged_bytes = writer.consumed
                paths.append(path)
        except SnapshotValidationError as error:
            raise _snapshot_failure(provider, error) from None
        except ProviderDataLimitError:
            raise CollectionFailure(
                provider,
                "provider_limit_exceeded",
                f"Provider {provider!r} data exceeds collection safety limits.",
            ) from None
        except OSError:
            raise CollectionFailure(
                provider,
                "provider_collection_failed",
                f"Provider {provider!r} collection failed.",
            ) from None
    return staged


def _load_staged_batches(paths: list[Path]) -> Iterator[CollectionBatch]:
    for path in paths:
        with path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
        raw_scopes = payload["authoritative_subagent_scopes"]
        yield CollectionBatch(
            Snapshot.from_dict(payload["snapshot"]),
            (
                frozenset((str(item[0]), str(item[1])) for item in raw_scopes)
                if raw_scopes is not None
                else None
            ),
        )


def _wire_snapshot(batch: CollectionBatch) -> Snapshot:
    """Return the snapshot to transfer, marking bounded batches as partial.

    A batch that must not replace any subagent graph becomes a partial snapshot,
    which receivers ingest with the same empty authoritative scope set (ADR 0012).
    """
    scopes = batch.authoritative_subagent_scopes
    if scopes is None:
        return batch.snapshot
    if scopes:
        raise CollectionFailure(
            batch.snapshot.provider,
            "invalid_snapshot",
            f"Provider {batch.snapshot.provider!r} produced an invalid metadata "
            "snapshot.",
        )
    batch.snapshot.partial = True
    return batch.snapshot


def _carries_records(snapshot: Snapshot) -> bool:
    return any(
        getattr(snapshot, name)
        for name in (
            "conversations",
            "turns",
            "model_calls",
            "tool_calls",
            "work_items",
            "context_samples",
            "turn_settings",
            "compaction_events",
            "rate_limit_samples",
            "subagents",
            "git_commits",
        )
    )


def _collection_mode(
    incremental: bool | None,
) -> Literal["forced", "automatic", "never"]:
    if incremental:
        return "forced"
    return "never" if incremental is False else "automatic"


class _RemoteBatchFailed(Exception):
    """One provider's batch could not be sent; its remaining batches are skipped."""

    def __init__(self, code: str = "remote_sync_failed") -> None:
        super().__init__(code)
        self.code = code


def _sync_incrementally(
    plans: list[_PlannedCollection],
    mappings: list[tuple[str, str]],
    client_factory: Callable[[], SyncClient],
    *,
    strict: bool,
    json_output: bool,
    trigger: IncrementalTrigger,
    git_result: GitActivityResult | None = None,
) -> None:
    """Send every planned provider, batched providers as partial snapshots.

    Each batch is sent as soon as it is collected, split to the collector's request
    bound, and acknowledged before the next one, so a rerun after any failure is
    safe. A collector failure, or a conversation too large for one request, stops
    only that provider's remaining batches.
    """
    from cli_consumption.snapshot_split import split_partial_snapshot
    from cli_consumption.sync import request_size

    batched = {plan.spec.name for plan in plans if plan.batched}
    outcomes: dict[str, dict[str, Any]] = {}
    failures = 0

    def outcome(provider: str) -> dict[str, Any]:
        return outcomes.setdefault(
            provider,
            {
                "provider": provider,
                "status": "succeeded",
                "batched": provider in batched,
                "batches": 0,
                "requests": 0,
                "received": 0,
                "written": 0,
                "skipped": 0,
                "malformed": 0,
                "batch_duplicates": 0,
                "oversized": 0,
            },
        )

    if trigger == "automatic" and batched and not json_output:
        typer.echo(
            "Collection limits exceeded; sending bounded batches: "
            + ", ".join(sorted(batched))
            + "."
        )
    try:
        with (
            _provider_batches(plans, mappings, strict=strict) as streams,
            client_factory() as client,
        ):
            for plan, batches in streams:
                item = outcome(plan.label)
                try:
                    for batch in batches:
                        snapshot = _wire_snapshot(batch)
                        item["malformed"] += snapshot.malformed_records
                        item["batch_duplicates"] += snapshot.duplicate_conversations
                        item["oversized"] += batch.oversized_groups
                        if snapshot.partial and not _carries_records(snapshot):
                            continue
                        try:
                            max_bytes = client.max_request_bytes
                        except Exception:  # Remote errors stay generic.
                            raise _RemoteBatchFailed from None
                        try:
                            parts = split_partial_snapshot(
                                snapshot, max_bytes, measure=request_size
                            )
                        except SnapshotValidationError as error:
                            raise _RemoteBatchFailed(
                                "provider_limit_exceeded"
                                if error.code == "snapshot_too_large"
                                else "remote_sync_failed"
                            ) from None
                        try:
                            for part in parts:
                                result = client.send_snapshot(part)
                                item["requests"] += 1
                                item["received"] += result["received"]
                                item["written"] += result["written"]
                                item["skipped"] += result["skipped"]
                        except Exception:  # Remote errors stay generic.
                            raise _RemoteBatchFailed from None
                        item["batches"] += 1
                except _RemoteBatchFailed as error:
                    failures += 1
                    item["status"] = "failed"
                    item["error"] = {"code": error.code}
                    close = getattr(batches, "close", None)
                    if close is not None:
                        close()
                    if not json_output:
                        reason = (
                            "a conversation is larger than the collector accepts "
                            "in one request"
                            if error.code == "provider_limit_exceeded"
                            else "failed"
                        )
                        typer.echo(
                            f"Remote ingestion {plan.label} {reason} after "
                            f"{item['batches']} batch(es); rerun is safe.",
                            err=True,
                        )
                    continue
                if not json_output:
                    typer.echo(
                        f"Remote ingestion {plan.label}: "
                        f"{item['batches']} batches, {item['written']} written, "
                        f"{item['skipped']} unchanged, "
                        f"{item['malformed']} malformed"
                        + _oversized_note(item["oversized"])
                        + "."
                    )
    except CollectionFailure as error:
        if error.provider in outcomes:
            outcomes[error.provider]["status"] = "failed"
            outcomes[error.provider]["error"] = {"code": error.code}
        if json_output:
            _emit_sync_json(
                list(outcomes.values()),
                complete=False,
                error_code=error.code,
                trigger=trigger,
                git_result=git_result,
            )
            raise typer.Exit(code=2) from None
        sent = sum(item["batches"] for item in outcomes.values())
        suffix = f" {sent} earlier batch(es) were sent; rerun is safe." if sent else ""
        typer.echo(error.message + suffix, err=True)
        raise typer.Exit(code=2) from None
    except Exception:  # Endpoint and client errors are untrusted and stay generic.
        if json_output:
            _emit_sync_json(
                list(outcomes.values()),
                complete=False,
                error_code="remote_sync_failed",
                trigger=trigger,
            )
            raise typer.Exit(code=2) from None
        typer.echo("Remote synchronization failed.", err=True)
        raise typer.Exit(code=2) from None

    complete = failures == 0
    if json_output:
        _emit_sync_json(
            list(outcomes.values()),
            complete=complete,
            trigger=trigger,
            git_result=git_result,
        )
    elif failures:
        typer.echo(
            f"Synchronization partially completed: {len(outcomes) - failures} "
            f"succeeded, {failures} failed.",
            err=True,
        )
    if git_result is not None and not json_output:
        typer.echo(_git_summary_line(git_result))
    if not complete:
        raise typer.Exit(code=2)


def _create_snapshot_files(
    plans: list[_PlannedCollection],
    mappings: list[tuple[str, str]],
    output: Path,
    signing_key: Path,
    *,
    strict: bool,
    json_output: bool,
    trigger: IncrementalTrigger,
    git_result: GitActivityResult | None = None,
) -> None:
    """Write planned providers as signed files, batched providers as partial ones."""
    from cli_consumption.snapshot_files import SnapshotFileError, SnapshotFileSetWriter

    try:
        writer = SnapshotFileSetWriter(output, signing_key)
    except SnapshotFileError as error:
        _abort_snapshot(error.code, json_output=json_output)
    providers: list[str] = []
    malformed = oversized = 0
    placeholder: Snapshot | None = None
    try:
        with _provider_batches(plans, mappings, strict=strict) as streams:
            for plan, batches in streams:
                if plan.label not in providers:
                    providers.append(plan.label)
                for batch in batches:
                    snapshot = _wire_snapshot(batch)
                    malformed += snapshot.malformed_records
                    oversized += batch.oversized_groups
                    if snapshot.partial and not _carries_records(snapshot):
                        placeholder = placeholder or snapshot
                        continue
                    writer.add(snapshot)
        if not writer.snapshots and placeholder is not None:
            writer.add(placeholder)
        files = writer.finish()
    except CollectionFailure as error:
        writer.abort()
        _abort_snapshot(error.code, json_output=json_output)
    except (OSError, SnapshotFileError, SnapshotValidationError) as error:
        writer.abort()
        _abort_snapshot(
            getattr(error, "code", "snapshot_file_invalid"),
            json_output=json_output,
        )
    except Exception:
        writer.abort()
        _abort_snapshot("local_collection_failed", json_output=json_output)
    result = {
        "files": files,
        "incremental": True,
        "incremental_trigger": trigger,
        "malformed": malformed,
        "oversized": oversized,
        "providers": providers,
        "snapshots": writer.snapshots,
    }
    if git_result is not None:
        result["git_activity"] = git_result.summary()
    if json_output:
        typer.echo(json.dumps(result, sort_keys=True, separators=(",", ":")))
        return
    layout = "one file" if files == 1 else f"{files} numbered part files"
    typer.echo(
        f"Wrote {writer.snapshots} signed metadata snapshots in {layout}"
        + _oversized_note(oversized)
        + "."
    )
    if git_result is not None:
        typer.echo(_git_summary_line(git_result))


def _ingest_batch(
    engine: Engine,
    batch: CollectionBatch,
    summaries: dict[str, IncrementalIngestion],
    batched: set[str],
) -> None:
    """Ingest one collection batch and add its counters to the provider summary."""
    snapshot = batch.snapshot
    try:
        result = ingest_snapshot(
            engine,
            snapshot,
            authoritative_subagent_scopes=batch.authoritative_subagent_scopes,
            record_unchanged=False,
        )
    except SnapshotValidationError as error:
        raise _snapshot_failure(snapshot.provider, error) from None
    if snapshot.git_commits:
        return
    summary = summaries.setdefault(
        snapshot.provider,
        {
            "provider": snapshot.provider,
            "batched": snapshot.provider in batched,
            "batches": 0,
            "received": 0,
            "written": 0,
            "skipped": 0,
            "malformed": 0,
            "batch_duplicates": 0,
            "oversized": 0,
        },
    )
    summary["batches"] += 1
    summary["received"] += result.received
    summary["written"] += result.written
    summary["skipped"] += result.skipped
    summary["malformed"] += snapshot.malformed_records
    summary["batch_duplicates"] += snapshot.duplicate_conversations
    summary["oversized"] += batch.oversized_groups


def _collection_inputs(
    provider: str,
    source_values: list[str] | None,
    project_values: list[str] | None,
    *,
    warn_unavailable: bool = False,
) -> tuple[list[tuple[AdapterSpec, list[tuple[str, Path]]]], list[tuple[str, str]]]:
    spec = resolve_adapter_spec(provider) if provider != "all" else None
    if provider != "all" and spec is None:
        raise typer.BadParameter(
            f"Provider {provider!r} is not implemented yet. Run `providers` for status."
        )
    mappings = _parse_project_mappings(project_values or [])
    if spec is not None:
        if source_values:
            return [(spec, _parse_sources(source_values, spec))], mappings
        selected, sources = _detected_sources(spec, warn_unavailable)
        if not sources:
            raise typer.BadParameter(f"Missing provider data for {spec.name}.")
        return [(selected, sources)], mappings

    inputs: list[tuple[AdapterSpec, list[tuple[str, Path]]]] = []
    if source_values:
        sources = _parse_source_values(source_values)
        matched_labels: set[str] = set()
        for candidate in ADAPTER_SPECS:
            matched = [
                source
                for source in sources
                if has_provider_data(candidate, source[1], for_collection=True)
            ]
            if matched:
                matched_labels.update(label for label, _ in matched)
                inputs.append((candidate, matched))
        unmatched = [label for label, _ in sources if label not in matched_labels]
        if unmatched:
            raise typer.BadParameter(
                "No supported provider data detected for source labels: "
                + ", ".join(unmatched)
            )
    else:
        for candidate in ADAPTER_SPECS:
            selected, sources = _detected_sources(candidate, warn_unavailable)
            if sources:
                inputs.append((selected, sources))
    if not inputs:
        raise typer.BadParameter("No supported provider data detected.")
    return inputs, mappings


def _plan_collection(
    provider: str,
    source_values: list[str] | None,
    project_values: list[str] | None,
    *,
    mode: Literal["forced", "automatic", "never"],
) -> tuple[list[_PlannedCollection], list[tuple[str, str]]]:
    """Collect each provider once, deferring to batches only where allowed.

    ``forced`` defers every provider to batch iteration without collecting it here.
    ``automatic`` collects normally and switches an incremental-capable provider to
    bounded batches only when it exceeds an aggregate candidate, read, or
    normalized-record limit, or a per-file size limit that batches isolate and skip.
    ``never`` keeps the all-or-nothing behavior.
    """
    inputs, mappings = _collection_inputs(
        provider, source_values, project_values, warn_unavailable=True
    )
    plans = [
        _plan_provider(spec, sources, mappings, mode=mode) for spec, sources in inputs
    ]
    return plans, mappings


def _plan_provider(
    spec: AdapterSpec,
    sources: list[tuple[str, Path]],
    mappings: list[tuple[str, str]],
    *,
    mode: Literal["forced", "automatic", "never"],
) -> _PlannedCollection:
    """Plan one provider; see ``_plan_collection`` for the modes."""
    capable = isinstance(spec.adapter_type(), IncrementalAdapter)
    if mode == "forced":
        return _PlannedCollection(spec, sources, None, capable)
    try:
        snapshot = _collect_adapter(
            spec,
            sources,
            mappings,
            switchable=capable and mode == "automatic",
            batch_hint=capable and mode == "never",
        )
    except _AggregateLimitExceeded:
        return _PlannedCollection(spec, sources, None, True)
    return _PlannedCollection(spec, sources, snapshot, False)


def _iter_planned_batches(
    plans: list[_PlannedCollection],
    mappings: list[tuple[str, str]],
    counter: _BatchCounter | None = None,
) -> Iterator[CollectionBatch]:
    counter = counter or _BatchCounter()
    for plan in plans:
        spec = plan.spec
        token = ACTIVE_NORMALIZATION_VERSION.set(spec.normalization_version)
        try:
            if plan.snapshot is not None:
                batches_for_adapter: Iterator[CollectionBatch] = iter(
                    (CollectionBatch(plan.snapshot),)
                )
            else:
                adapter = spec.adapter_type()
                batches_for_adapter = (
                    adapter.collect_incrementally(plan.sources, mappings)
                    if plan.batched and isinstance(adapter, IncrementalAdapter)
                    else iter(
                        (CollectionBatch(adapter.collect(plan.sources, mappings)),)
                    )
                )
            for batch in batches_for_adapter:
                counter.count += 1
                if counter.count > MAX_INCREMENTAL_BATCHES:
                    raise ProviderDataLimitError(
                        "provider_incremental_batch_limit_exceeded"
                    )
                _stamp_normalization_version(batch.snapshot, spec)
                yield batch
        except ProviderDataLimitError:
            raise CollectionFailure(
                spec.name,
                "provider_limit_exceeded",
                f"Provider {spec.name!r} data exceeds collection safety limits.",
            ) from None
        except UnsupportedProviderFormat:
            raise CollectionFailure(
                spec.name,
                "provider_format_incompatible",
                f"Provider {spec.name!r} data format is incompatible.",
            ) from None
        except SnapshotValidationError as error:
            raise _snapshot_failure(spec.name, error) from None
        except Exception:
            raise CollectionFailure(
                spec.name,
                "provider_collection_failed",
                f"Provider {spec.name!r} collection failed.",
            ) from None
        finally:
            ACTIVE_NORMALIZATION_VERSION.reset(token)


def _collect_adapter(
    spec: AdapterSpec,
    sources: list[tuple[str, Path]],
    mappings: list[tuple[str, str]],
    *,
    switchable: bool = False,
    batch_hint: bool = False,
) -> Snapshot:
    token = ACTIVE_NORMALIZATION_VERSION.set(spec.normalization_version)
    try:
        snapshot = spec.adapter_type().collect(sources, mappings)
        _stamp_normalization_version(snapshot, spec)
        return snapshot
    except (ProviderDataLimitError, SnapshotValidationError) as error:
        if switchable and is_batchable_limit(error):
            raise _AggregateLimitExceeded from None
        failure = (
            _snapshot_failure(spec.name, error)
            if isinstance(error, SnapshotValidationError)
            else CollectionFailure(
                spec.name,
                "provider_limit_exceeded",
                f"Provider {spec.name!r} data exceeds collection safety limits.",
            )
        )
        if batch_hint and is_batchable_limit(error):
            # --no-incremental deliberately keeps the all-or-nothing failure.
            failure.message += (
                " Omit --no-incremental to collect it in bounded batches."
            )
        raise failure from None
    except UnsupportedProviderFormat:
        raise CollectionFailure(
            spec.name,
            "provider_format_incompatible",
            f"Provider {spec.name!r} data format is incompatible.",
        ) from None
    except Exception:
        raise CollectionFailure(
            spec.name,
            "provider_collection_failed",
            f"Provider {spec.name!r} collection failed.",
        ) from None
    finally:
        ACTIVE_NORMALIZATION_VERSION.reset(token)


def _stamp_normalization_version(snapshot: Snapshot, spec: AdapterSpec) -> None:
    for conversation in snapshot.conversations:
        conversation["normalization_version"] = spec.normalization_version


def _snapshot_failure(
    provider: str, error: SnapshotValidationError
) -> CollectionFailure:
    if error.code == "snapshot_too_large":
        return CollectionFailure(
            provider,
            "provider_limit_exceeded",
            f"Provider {provider!r} data exceeds collection safety limits.",
        )
    return CollectionFailure(
        provider,
        "invalid_snapshot",
        f"Provider {provider!r} produced an invalid metadata snapshot.",
    )


def _detected_sources(
    spec: AdapterSpec, warn_unavailable: bool
) -> tuple[AdapterSpec, list[tuple[str, Path]]]:
    local = detect_local_sources(spec, for_collection=True)
    if local.home_unavailable and warn_unavailable:
        typer.echo(f"{spec.name}: {PROVIDER_HOME_UNAVAILABLE}", err=True)
    if local.adapter_type is not None:
        spec = replace(spec, adapter_type=local.adapter_type)
    machine = platform.node()
    return spec, [(machine, path) for path in local.paths]


def _parse_sources(
    values: list[str],
    spec: AdapterSpec,
) -> list[tuple[str, Path]]:
    result = _parse_source_values(values)
    for _, path in result:
        if not has_provider_data(spec, path, for_collection=True):
            expected = ", ".join(spec.markers)
            raise typer.BadParameter(
                f"Missing provider data ({expected}) under: {path}"
            )
    return result


def _parse_source_values(values: list[str]) -> list[tuple[str, Path]]:
    result: list[tuple[str, Path]] = []
    labels: set[str] = set()
    for index, value in enumerate(values, 1):
        if "=" in value:
            label, raw_path = value.split("=", 1)
        else:
            label, raw_path = f"machine-{index}", value
        label = label.strip()
        path = Path(raw_path).expanduser().resolve()
        if not label or label in labels:
            raise typer.BadParameter(
                f"Source labels must be non-empty and unique: {label!r}"
            )
        labels.add(label)
        result.append((label, path))
    return result


def _parse_project_mappings(values: list[str]) -> list[tuple[str, str]]:
    mappings: list[tuple[str, str]] = []
    for value in values:
        if "=" not in value:
            raise typer.BadParameter(
                f"Project mapping must be NAME=PATH_PREFIX: {value!r}"
            )
        name, prefix = (part.strip() for part in value.split("=", 1))
        if not name or not prefix:
            raise typer.BadParameter(f"Invalid project mapping: {value!r}")
        mappings.append((name, prefix.rstrip("/\\")))
    return mappings
