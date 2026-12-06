from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint, Double, Float, String, Table, inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.engine.reflection import Inspector
from sqlalchemy.exc import SQLAlchemyError

from cli_consumption.statusline_quota import QUOTA_TABLE


class SchemaCompatibilityError(RuntimeError):
    """The database cannot be safely adopted or migrated by this release."""


# Stable signed-bigint advisory-lock namespace for ``b"cli-cons"``.
POSTGRESQL_MIGRATION_LOCK = 7_164_216_750_902_308_467
SQLITE_MIGRATION_LOCK_TIMEOUT_MS = 15_000
CURRENT_DATABASE_REVISION = "0018"
TABLES_ADDED_IN_0018 = frozenset(
    {"vendor_claude_code_daily", "vendor_claude_code_organization"}
)
COLUMNS_ADDED_IN_0017: dict[str, frozenset[str]] = {
    "tool_calls": frozenset({"outcome", "outcome_source"}),
}
TABLES_ADDED_IN_0015 = frozenset(
    {
        "metric_series",
        "metric_identities",
        "metric_intervals",
        "metric_retention",
        "metric_write_budget",
    }
)
TABLE_ADDED_IN_0013 = "git_commits"
TABLE_ADDED_IN_0012 = "rate_limit_samples"
TABLE_ADDED_IN_0011 = "file_parse_cache"
TABLES_ADDED_AFTER_0010 = {
    *TABLES_ADDED_IN_0018,
    TABLE_ADDED_IN_0011,
    TABLE_ADDED_IN_0012,
    TABLE_ADDED_IN_0013,
    QUOTA_TABLE,
    *TABLES_ADDED_IN_0015,
}
COLUMNS_ADDED_IN_0010: dict[str, frozenset[str]] = {
    "conversations": frozenset({"normalization_version"}),
}
# Columns added after revision 0007. Published layouts up to 0007 lack them.
COLUMNS_ADDED_IN_0008: dict[str, frozenset[str]] = {
    "model_calls": frozenset({"cache_write_1h_input_tokens"}),
}
# Columns and indexes added after revision 0008. Published layouts up to 0008 lack
# them.
COLUMNS_ADDED_IN_0009: dict[str, frozenset[str]] = {
    "model_calls": frozenset({"dedup_key"}),
}
INDEXES_ADDED_IN_0009: dict[str, frozenset[str]] = {
    "model_calls": frozenset({"ix_model_calls_dedup_key"}),
}
# Everything a published layout up to 0007 lacks.
COLUMNS_ADDED_AFTER_0007: dict[str, frozenset[str]] = {
    table_name: COLUMNS_ADDED_IN_0008.get(table_name, frozenset())
    | COLUMNS_ADDED_IN_0009.get(table_name, frozenset())
    | COLUMNS_ADDED_IN_0010.get(table_name, frozenset())
    | COLUMNS_ADDED_IN_0017.get(table_name, frozenset())
    for table_name in (
        COLUMNS_ADDED_IN_0008.keys()
        | COLUMNS_ADDED_IN_0009.keys()
        | COLUMNS_ADDED_IN_0010.keys()
        | COLUMNS_ADDED_IN_0017.keys()
    )
}


BASELINE_COLUMNS: dict[str, frozenset[str]] = {
    "conversations": frozenset(
        {
            "id",
            "provider",
            "external_id",
            "source_machine",
            "project",
            "project_source",
            "started_at",
            "ended_at",
            "duration_seconds",
            "source",
            "models_json",
            "iterations",
            "model_calls",
            "tool_calls",
            "compactions",
            "event_count",
            "content_hash",
            "normalization_version",
            "input_tokens",
            "cached_input_tokens",
            "cache_write_input_tokens",
            "uncached_input_tokens",
            "output_tokens",
            "reasoning_output_tokens",
            "visible_output_tokens",
            "unattributed_tokens",
            "total_tokens",
        }
    ),
    "turns": frozenset(
        {
            "id",
            "conversation_id",
            "external_id",
            "started_at",
            "ended_at",
            "status",
            "duration_ms",
            "time_to_first_token_ms",
            "model_calls",
            "tool_calls",
            "input_tokens",
            "cached_input_tokens",
            "cache_write_input_tokens",
            "uncached_input_tokens",
            "output_tokens",
            "reasoning_output_tokens",
            "visible_output_tokens",
            "unattributed_tokens",
            "total_tokens",
        }
    ),
    "model_calls": frozenset(
        {
            "id",
            "conversation_id",
            "turn_id",
            "sequence",
            "timestamp",
            "model",
            "input_tokens",
            "cached_input_tokens",
            "cache_write_input_tokens",
            "uncached_input_tokens",
            "output_tokens",
            "reasoning_output_tokens",
            "visible_output_tokens",
            "unattributed_tokens",
            "total_tokens",
            "cache_write_1h_input_tokens",
            "dedup_key",
        }
    ),
    "tool_calls": frozenset(
        {
            "id",
            "conversation_id",
            "turn_id",
            "sequence",
            "timestamp",
            "tool_name",
            "outer_tool_name",
            "outcome",
            "outcome_source",
        }
    ),
    "work_items": frozenset(
        {
            "id",
            "conversation_id",
            "turn_id",
            "sequence",
            "kind",
            "tool_name",
            "started_at_ms",
            "completed_at_ms",
            "duration_ms",
            "status",
        }
    ),
    "context_samples": frozenset(
        {
            "id",
            "conversation_id",
            "turn_id",
            "sequence",
            "timestamp",
            "input_tokens",
            "context_window_tokens",
        }
    ),
    "turn_settings": frozenset(
        {
            "id",
            "conversation_id",
            "turn_id",
            "model",
            "effort",
            "collaboration_mode",
            "service_tier",
            "context_window_tokens",
        }
    ),
    "compaction_events": frozenset(
        {"id", "conversation_id", "turn_id", "sequence", "timestamp"}
    ),
    "subagents": frozenset(
        {
            "id",
            "provider",
            "source_machine",
            "parent_thread_id",
            "child_thread_id",
            "status",
            "created_at_ms",
            "updated_at_ms",
            "agent_nickname",
            "agent_role",
            "tokens_used",
        }
    ),
    "subagent_scopes": frozenset({"provider", "source_machine", "lock_version"}),
    "sync_receipts": frozenset({"idempotency_key", "ingestion_run_id"}),
    "dashboard_layouts": frozenset({"owner_key", "layout_json", "revision"}),
    TABLE_ADDED_IN_0012: frozenset(
        {
            "conversation_id",
            "sequence",
            "window",
            "window_minutes",
            "used_percent",
            "timestamp",
            "resets_at",
            "rate_limit_reached_type",
            "spend_control_reached",
        }
    ),
    TABLE_ADDED_IN_0013: frozenset(
        {
            "project",
            "fingerprint",
            "committed_at",
            "additions",
            "deletions",
            "files_changed",
            "author_identity",
        }
    ),
    "metric_series": frozenset({"id", "provider", "kind", "stream_key", "session_key"}),
    "metric_identities": frozenset({"series_id", "kind", "value"}),
    "metric_intervals": frozenset(
        {"series_id", "start_ns", "delta_end_ns", "end_ns", "value", "baseline"}
    ),
    "metric_retention": frozenset({"id", "cutoff_ns"}),
    "metric_write_budget": frozenset({"client", "second", "intervals", "series"}),
    "vendor_claude_code_daily": frozenset({"day", "totals", "identities"}),
    "vendor_claude_code_organization": frozenset({"id", "fingerprint"}),
    QUOTA_TABLE: frozenset(
        {"minute", "window", "observed_at", "used_percent", "resets_at"}
    ),
    TABLE_ADDED_IN_0011: frozenset({"key", "stamp", "digest", "read_bytes", "payload"}),
    "ingestion_runs": frozenset(
        {
            "id",
            "provider",
            "ingested_at",
            "conversations_received",
            "conversations_written",
            "conversations_skipped",
            "malformed_records",
            "duplicate_conversations",
        }
    ),
}


def _config(connection: Connection) -> Config:
    config = Config()
    config.set_main_option(
        "script_location", str(Path(__file__).with_name("migrations"))
    )
    config.attributes["connection"] = connection
    return config


def _preflight_unversioned(connection: Connection) -> None:
    from cli_consumption.storage import SCHEMA_TABLES

    inspector = inspect(connection)
    existing = set(inspector.get_table_names())
    for table_name in existing & BASELINE_COLUMNS.keys():
        columns = inspector.get_columns(table_name)
        primary_key_columns = set(
            inspector.get_pk_constraint(table_name).get("constrained_columns") or ()
        )
        actual = frozenset(column["name"] for column in columns)
        accepted = {BASELINE_COLUMNS[table_name]}
        if table_name == "subagents":
            accepted.add(BASELINE_COLUMNS[table_name] - {"agent_nickname"})
        if table_name == "dashboard_layouts":
            accepted.add(BASELINE_COLUMNS[table_name] - {"revision"})
        if table_name in COLUMNS_ADDED_IN_0009:
            accepted.add(
                BASELINE_COLUMNS[table_name] - COLUMNS_ADDED_IN_0009[table_name]
            )
        if table_name in COLUMNS_ADDED_IN_0017:
            accepted.add(
                BASELINE_COLUMNS[table_name] - COLUMNS_ADDED_IN_0017[table_name]
            )
        if table_name in COLUMNS_ADDED_AFTER_0007:
            accepted.add(
                BASELINE_COLUMNS[table_name] - COLUMNS_ADDED_AFTER_0007[table_name]
            )
        if actual not in accepted:
            _reject_unpublished_schema()

        declared = cast(Table, SCHEMA_TABLES[table_name].__table__)
        declared_columns = {column.name: column for column in declared.columns}
        for column in columns:
            name = column["name"]
            if name == "agent_nickname":
                if not _matches_legacy_nickname(column):
                    _reject_unpublished_schema()
                continue
            expected = declared_columns[name]
            if (
                (name in primary_key_columns) != expected.primary_key
                or bool(column["nullable"]) != expected.nullable
                or not _matching_type(column["type"], expected.type)
                or column.get("default") is not None
            ):
                _reject_unpublished_schema()

        expected_indexes, actual_indexes = _index_signatures(
            inspector, table_name, declared
        )
        accepted_indexes = {expected_indexes}
        if table_name in INDEXES_ADDED_IN_0009:
            accepted_indexes.add(
                frozenset(
                    signature
                    for signature in expected_indexes
                    if signature[0] not in INDEXES_ADDED_IN_0009[table_name]
                )
            )
        if table_name == "conversations":
            accepted_indexes.add(
                frozenset(
                    expected_indexes
                    - {("ix_conversations_ended_at", ("ended_at",), False)}
                )
            )
        if actual_indexes not in accepted_indexes:
            _reject_unpublished_schema()

        expected_foreign_keys = {
            (
                tuple(element.parent.name for element in constraint.elements),
                constraint.referred_table.name,
                tuple(element.column.name for element in constraint.elements),
                (constraint.ondelete or "").upper(),
            )
            for constraint in declared.foreign_key_constraints
        }
        actual_foreign_keys = {
            (
                tuple(foreign_key["constrained_columns"]),
                foreign_key["referred_table"],
                tuple(foreign_key["referred_columns"]),
                str(foreign_key.get("options", {}).get("ondelete", "")).upper(),
            )
            for foreign_key in inspector.get_foreign_keys(table_name)
        }
        if actual_foreign_keys != expected_foreign_keys:
            _reject_unpublished_schema()
        expected_checks = {
            constraint.name
            for constraint in declared.constraints
            if isinstance(constraint, CheckConstraint)
        }
        actual_checks = {
            constraint.get("name")
            for constraint in inspector.get_check_constraints(table_name)
        }
        accepted_checks = {frozenset(expected_checks)}
        if table_name == "dashboard_layouts":
            accepted_checks.add(frozenset())
        if frozenset(
            actual_checks
        ) not in accepted_checks or inspector.get_unique_constraints(table_name):
            _reject_unpublished_schema()


def _matches_declared_layout(
    connection: Connection,
    table_names: frozenset[str],
    omitted_columns: Mapping[str, frozenset[str]] | None = None,
    omitted_indexes: Mapping[str, frozenset[str]] | None = None,
) -> bool:
    from cli_consumption.storage import SCHEMA_TABLES

    inspector = inspect(connection)
    existing = set(inspector.get_table_names())
    if not table_names.issubset(existing):
        return False
    omitted = omitted_columns or {}
    for table_name in table_names:
        model = SCHEMA_TABLES[table_name]
        declared = cast(Table, model.__table__)
        if {column["name"] for column in inspector.get_columns(table_name)} != {
            column.name for column in declared.columns
        } - omitted.get(table_name, frozenset()):
            return False
        if not _declared_indexes_match(
            inspector,
            table_name,
            declared,
            (omitted_indexes or {}).get(table_name, frozenset()),
        ):
            return False
    return True


def _index_signatures(
    inspector: Inspector,
    table_name: str,
    declared: Table,
) -> tuple[frozenset[tuple[object, ...]], frozenset[tuple[object, ...]]]:
    expected = frozenset(
        (
            index.name,
            tuple(column.name for column in index.columns),
            bool(index.unique),
        )
        for index in declared.indexes
    )
    actual = frozenset(
        (
            index["name"],
            tuple(index["column_names"]),
            bool(index["unique"]),
        )
        for index in inspector.get_indexes(table_name)
    )
    return expected, actual


def _declared_indexes_match(
    inspector: Inspector,
    table_name: str,
    declared: Table,
    omitted: frozenset[str] = frozenset(),
) -> bool:
    expected, actual = _index_signatures(inspector, table_name, declared)
    return actual == {
        signature for signature in expected if signature[0] not in omitted
    }


def _matches_current_head_layout(connection: Connection) -> bool:
    from cli_consumption.storage import SCHEMA_TABLES

    return _matches_declared_layout(connection, frozenset(SCHEMA_TABLES))


def _matches_exact_current_layout(connection: Connection) -> bool:
    """Return whether every published table matches the current ORM contract."""
    from cli_consumption.storage import SCHEMA_TABLES

    inspector = inspect(connection)
    if set(inspector.get_table_names()) != {*SCHEMA_TABLES, "alembic_version"}:
        return False
    version_columns = inspector.get_columns("alembic_version")
    if len(version_columns) != 1:
        return False
    version_column = version_columns[0]
    if (
        version_column["name"] != "version_num"
        or bool(version_column["nullable"])
        or version_column.get("default") is not None
        or not _matching_type(version_column["type"], String(32))
        or set(
            inspector.get_pk_constraint("alembic_version").get("constrained_columns")
            or ()
        )
        != {"version_num"}
    ):
        return False
    if (
        inspector.get_indexes("alembic_version")
        or inspector.get_foreign_keys("alembic_version")
        or inspector.get_check_constraints("alembic_version")
        or inspector.get_unique_constraints("alembic_version")
    ):
        return False

    for table_name, model in SCHEMA_TABLES.items():
        declared = cast(Table, model.__table__)
        columns = inspector.get_columns(table_name)
        if [column["name"] for column in columns] != [
            column.name for column in declared.columns
        ]:
            return False
        primary_key_columns = set(
            inspector.get_pk_constraint(table_name).get("constrained_columns") or ()
        )
        for column in columns:
            expected = declared.columns[column["name"]]
            if (
                (column["name"] in primary_key_columns) != expected.primary_key
                or bool(column["nullable"]) != expected.nullable
                or not _matching_type(column["type"], expected.type)
                or column.get("default") is not None
            ):
                return False

        if not _declared_indexes_match(inspector, table_name, declared):
            return False

        expected_foreign_keys = {
            (
                tuple(element.parent.name for element in constraint.elements),
                constraint.referred_table.name,
                tuple(element.column.name for element in constraint.elements),
                (constraint.ondelete or "").upper(),
            )
            for constraint in declared.foreign_key_constraints
        }
        actual_foreign_keys = {
            (
                tuple(foreign_key["constrained_columns"]),
                foreign_key["referred_table"],
                tuple(foreign_key["referred_columns"]),
                str(foreign_key.get("options", {}).get("ondelete", "")).upper(),
            )
            for foreign_key in inspector.get_foreign_keys(table_name)
        }
        if actual_foreign_keys != expected_foreign_keys:
            return False
        expected_checks = {
            constraint.name
            for constraint in declared.constraints
            if isinstance(constraint, CheckConstraint)
        }
        actual_checks = {
            constraint.get("name")
            for constraint in inspector.get_check_constraints(table_name)
        }
        if actual_checks != expected_checks or inspector.get_unique_constraints(
            table_name
        ):
            return False
    return True


def verify_current_database_schema(connection: Connection) -> None:
    """Verify the exact current schema without adopting or migrating it."""
    try:
        current_heads = tuple(
            MigrationContext.configure(connection).get_current_heads()
        )
        if current_heads != (CURRENT_DATABASE_REVISION,) or not (
            _matches_exact_current_layout(connection)
        ):
            raise SchemaCompatibilityError("Database schema is incompatible")
    except SchemaCompatibilityError:
        raise
    except (OSError, SQLAlchemyError):
        raise
    except Exception:
        raise SchemaCompatibilityError("Database schema is incompatible") from None


def _matches_revision_0004_layout(connection: Connection) -> bool:
    from cli_consumption.storage import SCHEMA_TABLES

    inspector = inspect(connection)
    if "sync_receipts" in inspector.get_table_names():
        return False
    return _matches_declared_layout(
        connection,
        frozenset(SCHEMA_TABLES)
        - {
            "sync_receipts",
            "dashboard_layouts",
            *TABLES_ADDED_AFTER_0010,
        },
        COLUMNS_ADDED_AFTER_0007,
        INDEXES_ADDED_IN_0009,
    )


def _matches_revision_0005_layout(connection: Connection) -> bool:
    from cli_consumption.storage import SCHEMA_TABLES

    inspector = inspect(connection)
    if "dashboard_layouts" in inspector.get_table_names():
        return False
    return _matches_declared_layout(
        connection,
        frozenset(SCHEMA_TABLES) - {"dashboard_layouts", *TABLES_ADDED_AFTER_0010},
        COLUMNS_ADDED_AFTER_0007,
        INDEXES_ADDED_IN_0009,
    )


def _matches_revision_0006_layout(connection: Connection) -> bool:
    """Recognize the published pre-CAS layout table for safe legacy adoption."""
    from cli_consumption.storage import SCHEMA_TABLES

    if not _matches_declared_layout(
        connection,
        frozenset(SCHEMA_TABLES) - {"dashboard_layouts", *TABLES_ADDED_AFTER_0010},
        COLUMNS_ADDED_AFTER_0007,
        INDEXES_ADDED_IN_0009,
    ):
        return False
    inspector = inspect(connection)
    if set(inspector.get_table_names()) != set(SCHEMA_TABLES) - TABLES_ADDED_AFTER_0010:
        return False
    columns = inspector.get_columns("dashboard_layouts")
    if [column["name"] for column in columns] != ["owner_key", "layout_json"]:
        return False
    primary = set(
        inspector.get_pk_constraint("dashboard_layouts").get("constrained_columns")
        or ()
    )
    return (
        primary == {"owner_key"}
        and _matching_type(columns[0]["type"], String(32))
        and _matching_type(
            columns[1]["type"],
            SCHEMA_TABLES["dashboard_layouts"].__table__.c.layout_json.type,
        )
        and not bool(columns[0]["nullable"])
        and not bool(columns[1]["nullable"])
        and not inspector.get_indexes("dashboard_layouts")
        and not inspector.get_foreign_keys("dashboard_layouts")
        and not inspector.get_check_constraints("dashboard_layouts")
        and not inspector.get_unique_constraints("dashboard_layouts")
    )


def _has_columns_added_after_0007(connection: Connection) -> bool:
    inspector = inspect(connection)
    existing = set(inspector.get_table_names())
    return any(
        columns & {column["name"] for column in inspector.get_columns(table_name)}
        for table_name, columns in COLUMNS_ADDED_AFTER_0007.items()
        if table_name in existing
    )


def _matches_revision_0007_layout(connection: Connection) -> bool:
    """Recognize the published layout before model-call cache-write durations."""
    from cli_consumption.storage import SCHEMA_TABLES

    return _matches_declared_layout(
        connection,
        frozenset(SCHEMA_TABLES) - TABLES_ADDED_AFTER_0010,
        COLUMNS_ADDED_AFTER_0007,
        INDEXES_ADDED_IN_0009,
    )


def _matches_revision_0008_layout(connection: Connection) -> bool:
    """Recognize the published layout before replicated-call keys."""
    from cli_consumption.storage import SCHEMA_TABLES

    return _matches_declared_layout(
        connection,
        frozenset(SCHEMA_TABLES) - TABLES_ADDED_AFTER_0010,
        COLUMNS_ADDED_IN_0009 | COLUMNS_ADDED_IN_0010 | COLUMNS_ADDED_IN_0017,
        INDEXES_ADDED_IN_0009,
    )


def _matches_revision_0009_layout(connection: Connection) -> bool:
    from cli_consumption.storage import SCHEMA_TABLES

    return _matches_declared_layout(
        connection,
        frozenset(SCHEMA_TABLES) - TABLES_ADDED_AFTER_0010,
        COLUMNS_ADDED_IN_0010 | COLUMNS_ADDED_IN_0017,
    )


def _matches_revision_0010_layout(connection: Connection) -> bool:
    from cli_consumption.storage import SCHEMA_TABLES

    return _matches_declared_layout(
        connection,
        frozenset(SCHEMA_TABLES) - TABLES_ADDED_AFTER_0010,
        COLUMNS_ADDED_IN_0017,
    )


def _matching_type(actual: object, expected: object) -> bool:
    actual_generic = getattr(actual, "as_generic", lambda: actual)()
    expected_generic = getattr(expected, "as_generic", lambda: expected)()
    if type(actual_generic) is not type(expected_generic):
        return isinstance(actual_generic, Double) and type(expected_generic) is Float
    if isinstance(expected_generic, String):
        return getattr(actual_generic, "length", None) == expected_generic.length
    return True


def _matches_legacy_nickname(column: Mapping[str, object]) -> bool:
    return (
        _matching_type(column["type"], String(255))
        and column["nullable"] is False
        and not column.get("primary_key")
    )


def _reject_unpublished_schema() -> None:
    raise SchemaCompatibilityError(
        "The unversioned database does not match a published schema"
    )


@contextmanager
def _migration_lock(connection: Connection):
    """Serialize one schema operation in a single database transaction."""
    dialect = connection.dialect.name
    if dialect == "sqlite":
        connection.exec_driver_sql(
            f"PRAGMA busy_timeout = {SQLITE_MIGRATION_LOCK_TIMEOUT_MS}"
        )
        connection.commit()
        transaction = connection.begin()
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    elif dialect == "postgresql":
        transaction = connection.begin()
        connection.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": POSTGRESQL_MIGRATION_LOCK},
        )
    else:  # pragma: no cover - guarded by the supported database backends
        raise RuntimeError("Unsupported database backend")
    try:
        yield
    except BaseException:
        transaction.rollback()
        raise
    else:
        transaction.commit()
    finally:
        if transaction.is_active:
            connection.rollback()


def upgrade_database(engine: Engine) -> None:
    """Adopt a legacy database and migrate it to this package's schema head."""
    try:
        with engine.connect() as connection, _migration_lock(connection):
            config = _config(connection)
            script = ScriptDirectory.from_config(config)
            expected_heads = tuple(script.get_heads())
            known_revisions = {item.revision for item in script.walk_revisions()}
            context = MigrationContext.configure(connection)
            current_heads = tuple(context.get_current_heads())
            adopt_revision: str | None = None
            if not current_heads:
                from cli_consumption.storage import SCHEMA_TABLES

                _preflight_unversioned(connection)
                existing = set(inspect(connection).get_table_names())
                pre_vendor = frozenset(SCHEMA_TABLES) - TABLES_ADDED_IN_0018
                if _matches_current_head_layout(connection):
                    adopt_revision = expected_heads[0]
                elif TABLES_ADDED_IN_0018.intersection(existing):
                    _reject_unpublished_schema()
                elif TABLES_ADDED_IN_0015.intersection(existing):
                    if existing != pre_vendor:
                        _reject_unpublished_schema()
                    if _matches_declared_layout(connection, pre_vendor):
                        adopt_revision = "0017"
                    elif _matches_declared_layout(
                        connection, pre_vendor, COLUMNS_ADDED_IN_0017
                    ):
                        adopt_revision = "0016"
                    else:
                        _reject_unpublished_schema()
                elif QUOTA_TABLE in existing:
                    if not _matches_declared_layout(
                        connection,
                        pre_vendor - TABLES_ADDED_IN_0015,
                        COLUMNS_ADDED_IN_0017,
                    ):
                        _reject_unpublished_schema()
                    adopt_revision = "0014"
                elif TABLE_ADDED_IN_0013 in existing:
                    if not _matches_declared_layout(
                        connection,
                        pre_vendor - TABLES_ADDED_IN_0015 - {QUOTA_TABLE},
                        COLUMNS_ADDED_IN_0017,
                    ):
                        _reject_unpublished_schema()
                    adopt_revision = "0013"
                elif TABLE_ADDED_IN_0012 in existing:
                    if not _matches_declared_layout(
                        connection,
                        pre_vendor
                        - TABLES_ADDED_IN_0015
                        - {TABLE_ADDED_IN_0013, QUOTA_TABLE},
                        COLUMNS_ADDED_IN_0017,
                    ):
                        _reject_unpublished_schema()
                    adopt_revision = "0012"
                elif TABLE_ADDED_IN_0011 in existing:
                    if not _matches_declared_layout(
                        connection,
                        pre_vendor
                        - TABLES_ADDED_IN_0015
                        - {TABLE_ADDED_IN_0012, TABLE_ADDED_IN_0013, QUOTA_TABLE},
                        COLUMNS_ADDED_IN_0017,
                    ):
                        _reject_unpublished_schema()
                    adopt_revision = "0011"
                elif _matches_revision_0010_layout(connection):
                    adopt_revision = "0010"
                elif _matches_revision_0009_layout(connection):
                    adopt_revision = "0009"
                elif _matches_revision_0008_layout(connection):
                    adopt_revision = "0008"
                elif _matches_revision_0007_layout(connection):
                    adopt_revision = "0007"
                elif _matches_revision_0006_layout(connection):
                    adopt_revision = "0006"
                elif _matches_revision_0005_layout(connection):
                    adopt_revision = "0005"
                elif _matches_revision_0004_layout(connection):
                    adopt_revision = "0004"
                elif _has_columns_added_after_0007(connection):
                    # Reject partial new layouts rather than replaying migrations
                    # that would collide with already-present columns.
                    _reject_unpublished_schema()
            elif any(head not in known_revisions for head in current_heads):
                raise SchemaCompatibilityError(
                    "The database schema is newer than or unknown to this package"
                )
            elif current_heads == expected_heads:
                return
            if adopt_revision is not None:
                command.stamp(config, adopt_revision)
            if adopt_revision != expected_heads[0]:
                command.upgrade(config, "head")
            migrated_heads = tuple(
                MigrationContext.configure(connection).get_current_heads()
            )
            if migrated_heads != expected_heads:
                raise SchemaCompatibilityError(
                    "The database did not reach the expected schema version"
                )
    except SchemaCompatibilityError:
        raise
    except Exception:
        raise SchemaCompatibilityError("Database schema migration failed") from None


def downgrade_database(engine: Engine, revision: str = "0001") -> None:
    """Downgrade to a known revision, never below the adopted baseline."""
    try:
        with engine.connect() as connection, _migration_lock(connection):
            config = _config(connection)
            script = ScriptDirectory.from_config(config)
            known_revisions = {item.revision for item in script.walk_revisions()}
            if revision not in known_revisions:
                raise SchemaCompatibilityError(
                    "The requested database schema revision is unknown"
                )
            current_heads = tuple(
                MigrationContext.configure(connection).get_current_heads()
            )
            if not current_heads or any(
                head not in known_revisions for head in current_heads
            ):
                raise SchemaCompatibilityError(
                    "The current database schema revision is unknown"
                )
            command.downgrade(config, revision)
            migrated_heads = tuple(
                MigrationContext.configure(connection).get_current_heads()
            )
            if migrated_heads != (revision,):
                raise SchemaCompatibilityError(
                    "The database did not reach the requested schema version"
                )
    except SchemaCompatibilityError:
        raise
    except Exception:
        raise SchemaCompatibilityError("Database schema migration failed") from None
