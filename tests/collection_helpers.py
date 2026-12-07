"""Replace provider collection in CLI tests with prepared complete snapshots."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from cli_consumption.adapters.registry import ADAPTER_SPECS, resolve_adapter_spec
from cli_consumption.commands import _collection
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
    ) -> tuple[list[_collection._PlannedCollection], list[tuple[str, str]]]:
        snapshots = collect(provider, source_values, project_values)
        return [
            _collection._PlannedCollection(
                resolve_adapter_spec(snapshot.provider) or ADAPTER_SPECS[0],
                [],
                snapshot,
                False,
            )
            for snapshot in snapshots
        ], []

    monkeypatch.setattr(_collection, "_plan_collection", plan)
