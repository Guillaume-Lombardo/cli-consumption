"""Provider discovery, collection planning, and bounded local ingestion."""

from __future__ import annotations

import json
import os
import platform
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Never, TextIO, TypedDict

import typer
from sqlalchemy.engine import Engine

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
    has_provider_data,
    resolve_adapter_spec,
)
from cli_consumption.commands._common import (
    GIT_ACTIVITY_LABEL,
    CollectionFailure,
    _open_database,
)
from cli_consumption.file_parse_cache import ACTIVE_NORMALIZATION_VERSION
from cli_consumption.git_activity import (
    GitActivityResult,
    GitActivitySettings,
    collect_git_activity,
    git_activity_snapshots,
)
from cli_consumption.models import Snapshot, SnapshotValidationError
from cli_consumption.storage import ingest_snapshot, validate_snapshot

MAX_INCREMENTAL_STAGING_BYTES = 4 * 1024 * 1024 * 1024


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
