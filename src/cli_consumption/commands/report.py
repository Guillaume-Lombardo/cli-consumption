"""Terminal usage reporting and budget commands."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Never

import typer

from cli_consumption.commands._common import CollectionFailure
from cli_consumption.dashboard_limits import (
    MAX_DASHBOARD_ESTIMATED_BYTES,
    MAX_DASHBOARD_INDEX_BYTES,
    MAX_DASHBOARD_RECORDS,
)
from cli_consumption.report_types import Breakdown, ReportView

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

    from cli_consumption.commands._collection import IncrementalIngestion
    from cli_consumption.dashboard import DashboardLimitError
    from cli_consumption.usage_report import UsageReport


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
    from cli_consumption.usage_report import (
        UsageQuery,
        UsageQueryError,
        aggregate_usage,
        parse_report_window,
        report_filters,
        resolve_timezone,
    )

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
    from cli_consumption.usage_report import (
        UsageQueryError,
        parse_report_window,
        report_filters,
    )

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
    from cli_consumption.usage_report import UsageQueryError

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
    from cli_consumption.commands._collection import (
        MAX_INCREMENTAL_BATCHES,
        _collection_inputs,
        _ingest_batch,
        _iter_planned_batches,
        _plan_provider,
    )
    from cli_consumption.usage_report import (
        UsageQuery,
        UsageQueryError,
        aggregate_usage,
        resolve_timezone,
    )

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
) -> "Iterator[Engine]":
    """Open, use, and dispose a database behind a fixed-code error boundary.

    Path expansion, engine construction, migrations, ingestion, and aggregation
    failures can carry URLs, paths, SQL statements, and bound parameters in their
    text, so they are reduced to fixed codes and never printed.
    ``require_existing`` opens a local SQLite file without ever creating it.
    ``share_safe`` only words the message of an exceeded selection limit.
    """
    import sqlite3

    from sqlalchemy.exc import SQLAlchemyError

    from cli_consumption.dashboard import DashboardLimitError
    from cli_consumption.schema import SchemaCompatibilityError
    from cli_consumption.storage import (
        MissingOptionalDependencyError,
        create_database_engine,
    )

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


def _emit_usage_report(report: "UsageReport", *, json_output: bool) -> None:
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
    error: "DashboardLimitError", *, share_safe: bool, json_output: bool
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
