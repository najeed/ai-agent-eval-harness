"""SQLite authorization and bounded observations of actual simulator state."""

import sqlite3
import time
from contextlib import contextmanager

from agentv_runtime.canonical import canonical_json_encode
from agentv_runtime.contracts import EvidenceBoundednessLimits


@contextmanager
def sql_guard(connection, *, read_only=False):
    native = connection.connection.driver_connection
    if not isinstance(native, sqlite3.Connection):
        raise ValueError("Only SQLite supports protected simulator observations")
    deadline = time.monotonic() + 2.0
    previous_length = native.setlimit(
        sqlite3.SQLITE_LIMIT_LENGTH, EvidenceBoundednessLimits.MAX_INLINE_BYTES
    )

    def authorize(action, first, second, database, trigger):
        protected = str(first).startswith(("_forensic", "_audit_"))
        trusted_trigger = bool(trigger and trigger.startswith("_audit_"))
        if action in {
            sqlite3.SQLITE_ATTACH,
            sqlite3.SQLITE_DETACH,
            sqlite3.SQLITE_PRAGMA,
            sqlite3.SQLITE_CREATE_TRIGGER,
            sqlite3.SQLITE_DROP_TRIGGER,
        }:
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION and second == "load_extension":
            return sqlite3.SQLITE_DENY
        if protected and not trusted_trigger:
            return sqlite3.SQLITE_DENY
        if read_only and action not in {
            sqlite3.SQLITE_SELECT,
            sqlite3.SQLITE_READ,
            sqlite3.SQLITE_FUNCTION,
            sqlite3.SQLITE_RECURSIVE,
        }:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    native.set_authorizer(authorize)
    native.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
    try:
        yield
    finally:
        native.set_authorizer(None)
        native.set_progress_handler(None, 0)
        native.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, previous_length)


def bounded_rows(result, max_items, max_bytes):
    rows = []
    for row in result:
        value = dict(row._mapping)
        if len(rows) >= max_items or len(canonical_json_encode([*rows, value])) > max_bytes:
            raise ValueError("Observation exceeds row or byte budget")
        rows.append(value)
    return rows


def actual_snapshot(engine, max_items, max_bytes):
    from sqlalchemy import inspect

    with engine.connect() as connection:
        connection.exec_driver_sql("BEGIN")
        inspector = inspect(connection)
        tables = {}
        remaining = max_items
        with sql_guard(connection, read_only=True):
            names = bounded_rows(
                connection.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                ),
                EvidenceBoundednessLimits.MAX_INLINE_ITEMS,
                max_bytes,
            )
        for table in names:
            name = table["name"]
            if name.startswith(("_forensic", "sqlite_")):
                continue
            quote = engine.dialect.identifier_preparer.quote_identifier
            columns = inspector.get_columns(name)
            ordering = ", ".join(quote(column["name"]) for column in columns)
            with sql_guard(connection, read_only=True):
                result = connection.exec_driver_sql(
                    f"SELECT * FROM {quote(name)} ORDER BY {ordering}"  # nosec B608
                )
                rows = bounded_rows(result, remaining, max_bytes)
            tables[name] = rows
            remaining -= len(rows)
            if len(canonical_json_encode(tables)) > max_bytes:
                raise ValueError("Observation exceeds byte budget")
        return {"tables": tables, "engine": "sqlite", "complete": True}
