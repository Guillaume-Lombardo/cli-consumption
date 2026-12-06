"""Offline snapshot creation and ingestion commands."""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Never

import typer

from cli_consumption.commands._common import (
    CollectionFailure,
    _open_database,
    _snapshot_label,
)
from cli_consumption.commands.collection import (
    GitActivityOption,
    GitAuthorsOption,
    GitDaysOption,
    GitIdentityOption,
    GitRepoOption,
    _git_settings,
    _GitAuthors,
    _GitIdentity,
)

if TYPE_CHECKING:
    from cli_consumption.commands._collection import (
        IncrementalTrigger,
        _PlannedCollection,
    )
    from cli_consumption.git_activity import GitActivityResult
    from cli_consumption.models import Snapshot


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
    from cli_consumption.commands._collection import (
        _collection_mode,
        _git_plans,
        _git_summary_line,
        _plan_collection,
    )
    from cli_consumption.models import SnapshotValidationError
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
    from cli_consumption.models import SnapshotValidationError
    from cli_consumption.snapshot_files import (
        SnapshotFileError,
        iter_verified_snapshots,
        snapshot_input_files,
        verify_snapshot_inputs,
    )
    from cli_consumption.storage import ingest_snapshot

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


def _create_snapshot_files(
    plans: "list[_PlannedCollection]",
    mappings: list[tuple[str, str]],
    output: Path,
    signing_key: Path,
    *,
    strict: bool,
    json_output: bool,
    trigger: "IncrementalTrigger",
    git_result: "GitActivityResult | None" = None,
) -> None:
    """Write planned providers as signed files, batched providers as partial ones."""
    from cli_consumption.commands._collection import (
        _carries_records,
        _git_summary_line,
        _oversized_note,
        _provider_batches,
        _wire_snapshot,
    )
    from cli_consumption.models import SnapshotValidationError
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
