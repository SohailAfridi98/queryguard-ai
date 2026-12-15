"""Database seeding, schema introspection, and safe read-only execution."""

from __future__ import annotations

from typing import Any

__all__ = [
    "ColumnInfo",
    "ExecutionResult",
    "QueryTimeoutError",
    "SafeSQLExecutor",
    "SchemaCatalog",
    "TableInfo",
    "introspect_schema",
    "seed_connection",
    "seed_database",
]


def __getattr__(name: str) -> Any:
    if name in ("ExecutionResult", "QueryTimeoutError", "SafeSQLExecutor"):
        from queryguard.db import executor

        return getattr(executor, name)
    if name in ("ColumnInfo", "SchemaCatalog", "TableInfo", "introspect_schema"):
        from queryguard.db import introspect

        return getattr(introspect, name)
    if name in ("seed_connection", "seed_database"):
        from queryguard.db import seed

        return getattr(seed, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
