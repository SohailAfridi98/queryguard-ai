"""Database seeding, schema introspection, and safe read-only execution."""

from __future__ import annotations

from typing import Any

__all__ = [
    "ColumnInfo",
    "ExecutionResult",
    "QueryTimeoutError",
    "SafeSQLExecutor",
    "SchemaCatalog",
    "SessionNotFoundError",
    "TableInfo",
    "UploadSession",
    "UploadSessionInfo",
    "UploadSessionManager",
    "UploadValidationError",
    "introspect_schema",
    "sanitize_table_name",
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
    if name in (
        "SessionNotFoundError",
        "UploadSession",
        "UploadSessionInfo",
        "UploadSessionManager",
        "UploadValidationError",
        "sanitize_table_name",
    ):
        from queryguard.db import session_manager

        return getattr(session_manager, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
