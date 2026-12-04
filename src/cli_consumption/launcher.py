"""Console entry point that keeps ``cli-consumption statusline`` fast.

Claude Code runs the status line after every assistant message, so it must answer
in well under 100 ms. Importing the Typer application loads SQLAlchemy, Pydantic,
and every adapter, which alone takes several hundred milliseconds. This launcher
dispatches ``statusline`` to its standard-library implementation and hands every
other command to the Typer application unchanged.
"""

from __future__ import annotations

import sys


def main() -> None:
    arguments = sys.argv[1:]
    if arguments[:1] == ["statusline"]:
        from cli_consumption.statusline import main as statusline

        raise SystemExit(statusline(arguments[1:]))
    from cli_consumption.cli import app

    app()
