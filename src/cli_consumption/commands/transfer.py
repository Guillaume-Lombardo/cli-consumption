"""Remote synchronization and database upload commands."""

import json
import os
from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated, Any, Never

import typer

from cli_consumption.commands._common import CollectionFailure, _snapshot_label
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
    from cli_consumption.sync import SyncClient


def _bounded_git_parts(snapshots: "list[Snapshot]", client: Any) -> "list[Snapshot]":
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
    ] = "CLI_CONSUMPTION_API_TOKEN",  # noqa: S107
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
    from cli_consumption.commands._collection import (
        _collection_mode,
        _git_plans,
        _git_summary_line,
        _plan_collection,
    )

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
    ] = "CLI_CONSUMPTION_API_TOKEN",  # noqa: S107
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
    from cli_consumption.snapshot_extraction import (
        SnapshotExtractionError,
        extract_snapshots,
    )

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


def _sync_diagnostics(snapshot: "Snapshot", *, status: str) -> dict[str, object]:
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
    trigger: "IncrementalTrigger | None" = None,
    git_result: "GitActivityResult | None" = None,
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


class _RemoteBatchFailed(Exception):
    """One provider's batch could not be sent; its remaining batches are skipped."""

    def __init__(self, code: str = "remote_sync_failed") -> None:
        super().__init__(code)
        self.code = code


def _sync_incrementally(
    plans: "list[_PlannedCollection]",
    mappings: list[tuple[str, str]],
    client_factory: "Callable[[], SyncClient]",
    *,
    strict: bool,
    json_output: bool,
    trigger: "IncrementalTrigger",
    git_result: "GitActivityResult | None" = None,
) -> None:
    """Send every planned provider, batched providers as partial snapshots.

    Each batch is sent as soon as it is collected, split to the collector's request
    bound, and acknowledged before the next one, so a rerun after any failure is
    safe. A collector failure, or a conversation too large for one request, stops
    only that provider's remaining batches.
    """
    from cli_consumption.commands._collection import (
        _carries_records,
        _git_summary_line,
        _oversized_note,
        _provider_batches,
        _wire_snapshot,
    )
    from cli_consumption.models import SnapshotValidationError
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
