from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from cli_consumption.storage import TABLES, create_database_engine, initialize_database


def read_table(engine: Engine, table_name: str) -> list[dict[str, Any]]:
    """Return a stable, dictionary-shaped view of one exported storage table."""
    initialize_database(engine)
    model = TABLES.get(table_name)
    if model is None:
        raise ValueError(f"Unknown table: {table_name}")
    with Session(engine) as session:
        rows = (
            session.execute(select(model).order_by(*model.__table__.primary_key))
            .scalars()
            .all()
        )
        return [
            {
                column.name: getattr(row, column.name)
                for column in model.__table__.columns
            }
            for row in rows
        ]


@contextmanager
def postgresql_engine() -> Iterator[Engine]:
    database_url = os.environ.get("TEST_POSTGRESQL_URL")
    if database_url is None:
        pytest.skip("TEST_POSTGRESQL_URL is not configured")
    schema_name = f"cli_consumption_test_{uuid.uuid4().hex}"
    admin_engine = create_database_engine(database_url)
    engine = None
    try:
        with admin_engine.begin() as connection:
            connection.execute(CreateSchema(schema_name))
        engine = create_engine(
            make_url(database_url).update_query_dict(
                {"options": f"-csearch_path={schema_name}"}
            )
        )
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(DropSchema(schema_name, cascade=True, if_exists=True))
        admin_engine.dispose()
