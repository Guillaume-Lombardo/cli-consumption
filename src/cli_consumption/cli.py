"""Typer application and console command registration."""

from typing import TYPE_CHECKING, Annotated

import typer

from cli_consumption.commands._common import GIT_ACTIVITY_LABEL as GIT_ACTIVITY_LABEL
from cli_consumption.commands._common import CollectionFailure as CollectionFailure
from cli_consumption.commands.collection import GitActivityOption as GitActivityOption
from cli_consumption.commands.collection import GitAuthorsOption as GitAuthorsOption
from cli_consumption.commands.collection import GitDaysOption as GitDaysOption
from cli_consumption.commands.collection import GitIdentityOption as GitIdentityOption
from cli_consumption.commands.collection import GitRepoOption as GitRepoOption
from cli_consumption.commands.collection import collect, providers, retry_links
from cli_consumption.commands.database import (
    export_command,
    import_claude_code_analytics,
    retention_command,
    show_claude_code_analytics,
)
from cli_consumption.commands.report import (
    budget_check_command,
    quick_command,
    report_command,
)
from cli_consumption.commands.server import mcp_command, serve
from cli_consumption.commands.snapshots import snapshot_create, snapshot_ingest
from cli_consumption.commands.transfer import sync, upload_database
from cli_consumption.report_types import Breakdown as Breakdown
from cli_consumption.report_types import ReportView as ReportView

if TYPE_CHECKING:
    from cli_consumption.commands._collection import (
        MAX_INCREMENTAL_STAGING_BYTES as MAX_INCREMENTAL_STAGING_BYTES,
    )
    from cli_consumption.commands._collection import BatchStreams as BatchStreams
    from cli_consumption.commands._collection import (
        IncrementalIngestion as IncrementalIngestion,
    )
    from cli_consumption.commands._collection import (
        IncrementalTrigger as IncrementalTrigger,
    )

app = typer.Typer(
    name="cli-consumption",
    help="Analyze AI coding CLI consumption without exporting conversation content.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)


def __getattr__(name: str) -> object:
    if name in (
        "BatchStreams",
        "IncrementalIngestion",
        "IncrementalTrigger",
        "MAX_INCREMENTAL_STAGING_BYTES",
    ):
        from cli_consumption.commands import _collection

        return getattr(_collection, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def version_callback(value: bool) -> None:
    if value:
        from cli_consumption import __version__

        typer.echo(__version__)
        raise typer.Exit


@app.callback()
def main(
    version: Annotated[
        bool | None,
        typer.Option("--version", callback=version_callback, is_eager=True),
    ] = None,
) -> None:
    """Collect locally, consolidate offline, or send snapshots to an API."""


def statusline_command(ctx: typer.Context) -> None:
    """Print a Claude Code status line from stdin JSON (see --help)."""
    # The console entry point dispatches this command before importing Typer; this
    # registration lists it in the help and serves programmatic invocations.
    from cli_consumption.statusline import main as statusline

    raise typer.Exit(code=statusline(ctx.args))


app.command()(providers)
app.command()(retry_links)
app.command()(collect)
app.command()(sync)
app.command("upload-db")(upload_database)
app.command("export")(export_command)
app.command("retention")(retention_command)
app.command("mcp")(mcp_command)
app.command("report")(report_command)
app.command("quick")(quick_command)
app.command(
    "statusline",
    context_settings={
        "allow_extra_args": True,
        "ignore_unknown_options": True,
        "help_option_names": [],
    },
    add_help_option=False,
)(statusline_command)
app.command()(serve)

snapshot_app = typer.Typer(
    help="Create and ingest signed, compressed metadata-only snapshot files.",
    no_args_is_help=True,
)
snapshot_app.command("create")(snapshot_create)
snapshot_app.command("ingest")(snapshot_ingest)
app.add_typer(snapshot_app, name="snapshot")

analytics_app = typer.Typer(help="Import and read vendor-reported usage.")
analytics_app.command("import")(import_claude_code_analytics)
analytics_app.command("show")(show_claude_code_analytics)
app.add_typer(analytics_app, name="claude-code-analytics")

budget_app = typer.Typer(help="Check local usage budgets.", no_args_is_help=True)
budget_app.command("check")(budget_check_command)
app.add_typer(budget_app, name="budget")
