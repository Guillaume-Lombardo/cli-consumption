"""Dependency-free value primitives shared by adapters and the status line.

This module imports only the standard library so that latency-sensitive readers,
such as ``cli-consumption statusline``, can normalize provider values without
loading the snapshot models.
"""

from __future__ import annotations

import math
import re

MAX_BIGINT = 9_223_372_036_854_775_807
SAFE_BASIC_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/+-]*")


def basic_label(value: object, maximum: int = 512) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return (
        value
        if 0 < len(value) <= maximum and SAFE_BASIC_LABEL.fullmatch(value)
        else None
    )


def counter(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    return min(MAX_BIGINT, max(0, int(value)))
