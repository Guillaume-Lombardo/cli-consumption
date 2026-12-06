"""Dashboard export, retention, and vendor analytics commands."""

import json
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer

from cli_consumption.commands._common import _open_database
from cli_consumption.commands.report import _abort_report, _usage_database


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
    from cli_consumption.dashboard import DashboardLimitError, generate_dashboard
    from cli_consumption.exporting import export_csv
    from cli_consumption.pricing import PricingError, load_pricing
    from cli_consumption.reporting import parse_export_window
    from cli_consumption.storage import initialize_database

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
    from cli_consumption.retention import retain_before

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

    from cli_consumption.storage import initialize_database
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
