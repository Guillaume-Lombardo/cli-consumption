from __future__ import annotations

import csv
import errno
import os
import stat
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TextIO, cast

from sqlalchemy import select
from sqlalchemy.engine import Connection, Engine

from cli_consumption.adapters.registry import ADAPTER_SPECS
from cli_consumption.pricing import PriceTable, bundled_pricing, estimate_stored_call
from cli_consumption.reporting import (
    ExportWindow,
    iter_report_rows,
    report_statement,
    reported_columns,
)
from cli_consumption.storage import TABLES, Conversation, initialize_database

FORMULA_PREFIXES = ("=", "+", "-", "@")
CONTROL_PREFIXES = ("\t", "\r", "\n")
# Read-time estimate columns appended to model_calls.csv (ADR 0008). An unpriced call
# leaves ``estimated_cost`` empty; it is never written as zero.
MODEL_CALL_COST_COLUMNS = (
    "estimated_cost",
    "pricing_currency",
    "pricing_version",
    "pricing_override_version",
)


def export_csv(
    engine: Engine,
    output: Path,
    *,
    window: ExportWindow | None = None,
    pricing: PriceTable | None = None,
) -> list[Path]:
    initialize_database(engine)
    prices = pricing or bundled_pricing()
    output.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    with engine.connect() as connection:
        for table_name in TABLES:
            path = output / f"{table_name}.csv"
            fieldnames = reported_columns(table_name)
            if table_name == "model_calls":
                fieldnames = [*fieldnames, *MODEL_CALL_COST_COLUMNS]
            _atomic_write_csv(
                path,
                lambda handle, table_name=table_name, fieldnames=fieldnames: _write_csv(
                    handle, connection, table_name, fieldnames, window, prices
                ),
            )
            written.append(path)
    return written


def _write_csv(
    handle: TextIO,
    connection: Connection,
    table_name: str,
    fieldnames: list[str],
    window: ExportWindow | None,
    prices: PriceTable,
) -> None:
    writer = csv.DictWriter(handle, fieldnames=fieldnames)
    writer.writeheader()
    rows = (
        _priced_model_calls(connection, window, prices)
        if table_name == "model_calls"
        else iter_report_rows(connection, table_name, window)
    )
    for row in rows:
        writer.writerow({key: _serialize_cell(row[key]) for key in fieldnames})


def _priced_model_calls(
    connection: Connection,
    window: ExportWindow | None,
    prices: PriceTable,
) -> Iterator[dict[str, Any]]:
    """Yield reported call rows with their read-time cost estimate."""
    semantics = {spec.name: spec.token_semantics for spec in ADAPTER_SPECS}
    calls = report_statement(
        connection, "model_calls", window, include_unreported=True
    ).subquery("selected_model_calls")
    conversation = Conversation.__table__
    statement = (
        select(calls, conversation.c.provider.label("conversation_provider"))
        .select_from(
            calls.outerjoin(conversation, conversation.c.id == calls.c.conversation_id)
        )
        .order_by(calls.c.id)
    )
    metadata = (
        prices.currency,
        prices.version,
        prices.override_version,
    )
    result = connection.execution_options(stream_results=True, yield_per=1_000).execute(
        statement
    )
    for row in result.mappings().yield_per(1_000):
        provider = row["conversation_provider"]
        cost = estimate_stored_call(
            prices,
            semantics.get(str(provider), "unavailable"),
            row,
        )
        yield {
            **row,
            # `str` keeps an exact value and uses scientific notation for tiny
            # override rates, so a cell stays bounded.
            "estimated_cost": None if cost is None else str(cost),
            "pricing_currency": metadata[0],
            "pricing_version": metadata[1],
            "pricing_override_version": metadata[2],
        }


def _atomic_write_csv(output: Path, writer: Callable[[TextIO], None]) -> None:
    temporary_path: Path | None = None
    try:
        existing_mode = stat.S_IMODE(output.stat().st_mode)
    except FileNotFoundError:
        existing_mode = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=output.parent,
            prefix=f".{output.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            if existing_mode is not None:
                os.chmod(temporary_path, existing_mode)
            writer(cast(TextIO, handle))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, output)
        _fsync_directory(output.parent)
    except BaseException:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise


def _fsync_directory(directory: Path) -> None:
    directory_flag = getattr(os, "O_DIRECTORY", None)
    if directory_flag is None:
        return
    try:
        descriptor = os.open(directory, os.O_RDONLY | directory_flag)
    except OSError as error:
        if error.errno in {errno.EINVAL, errno.ENOTSUP}:
            return
        raise
    try:
        os.fsync(descriptor)
    except OSError as error:
        if error.errno not in {errno.EINVAL, errno.ENOTSUP}:
            raise
    finally:
        os.close(descriptor)


def _serialize_cell(value: Any) -> Any:
    if value is None:
        return ""
    if not isinstance(value, str):
        return value

    candidate = value
    while candidate and candidate[0].isspace() and candidate[0] not in CONTROL_PREFIXES:
        candidate = candidate[1:]
    if candidate.startswith(FORMULA_PREFIXES + CONTROL_PREFIXES):
        return f"'{value}"
    return value
