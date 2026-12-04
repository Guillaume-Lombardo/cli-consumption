"""Analyze AI coding CLI usage without exporting conversation content."""

from __future__ import annotations

__all__ = ["__version__"]

# Resolved on first access: reading installed metadata costs more than the whole
# latency budget of ``cli-consumption statusline``, which never needs it.
__version__: str


def __getattr__(name: str) -> str:
    if name != "__version__":
        raise AttributeError(name)
    from importlib.metadata import PackageNotFoundError, version

    try:
        value = version("cli-consumption")
    except PackageNotFoundError:  # pragma: no cover - source tree without installation
        value = "0.0.0"
    globals()["__version__"] = value
    return value
