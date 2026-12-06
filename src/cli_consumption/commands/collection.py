"""Provider diagnostics and local collection commands."""

import json
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

if TYPE_CHECKING:
    from cli_consumption.git_activity import GitActivitySettings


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
) -> "GitActivitySettings":
    from cli_consumption.git_activity import GitActivityError, settings_from_options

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
    from cli_consumption.adapters.registry import (
        ADAPTER_SPECS,
        PROVIDER_HOME_UNAVAILABLE,
        detect_local_sources,
        diagnose_provider,
    )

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
    from cli_consumption.adapters._shared import ProviderDataLimitError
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
    from cli_consumption.commands._collection import _collect_local
    from cli_consumption.file_parse_cache import local_file_cache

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
