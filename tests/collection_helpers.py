"""Replace provider collection in CLI tests with prepared complete snapshots."""

from __future__ import annotations

from collections.abc import Callable

import pytest

import cli_consumption.cli as cli_module
from cli_consumption.adapters.registry import ADAPTER_SPECS, resolve_adapter_spec
from cli_consumption.models import Snapshot


def patch_collection(
    monkeypatch: pytest.MonkeyPatch,
    collect: Callable[..., list[Snapshot]],
) -> None:
    """Plan every returned snapshot as an already collected, unbatched provider."""

    def plan(
        provider: str,
        source_values: list[str] | None,
        project_values: list[str] | None,
        **_options: object,
    ) -> tuple[list[cli_module._PlannedCollection], list[tuple[str, str]]]:
        snapshots = collect(provider, source_values, project_values)
        return [
            cli_module._PlannedCollection(
                resolve_adapter_spec(snapshot.provider) or ADAPTER_SPECS[0],
                [],
                snapshot,
                False,
            )
            for snapshot in snapshots
        ], []

    monkeypatch.setattr(cli_module, "_plan_collection", plan)
