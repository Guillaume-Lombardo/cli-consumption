"""Shared command error and database helpers."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import typer

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

    from cli_consumption.models import Snapshot


GIT_ACTIVITY_LABEL = "git-activity"


def _snapshot_label(snapshot: Snapshot) -> str:
    return GIT_ACTIVITY_LABEL if snapshot.git_commits else snapshot.provider


class CollectionFailure(RuntimeError):
    """A classified provider failure containing only bounded presentation fields."""

    def __init__(self, provider: str, code: str, message: str) -> None:
        self.provider = provider
        self.code = code
        self.message = message
        super().__init__(code)


def _open_database(database: str | Path) -> Engine:
    from cli_consumption.storage import (
        MissingOptionalDependencyError,
        create_database_engine,
    )

    try:
        return create_database_engine(database)
    except MissingOptionalDependencyError as error:
        raise typer.BadParameter(str(error)) from None
