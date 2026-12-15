"""Safe read-only DuckDB SQL executor with AST guard and query timeout."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import duckdb
from pydantic import BaseModel

from queryguard.guard.sql_guard import SQLGuard, SQLGuardError


class QueryTimeoutError(TimeoutError):
    """Raised when a DuckDB query exceeds its configured execution timeout."""


class ExecutionResult(BaseModel):
    """Typed result returned by SafeSQLExecutor."""

    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    execution_ms: float
    sanitized_sql: str


class SafeSQLExecutor:
    """Executes validated read-only SQL queries against DuckDB with timeout enforcement."""

    def __init__(
        self,
        db_path: str | Path | duckdb.DuckDBPyConnection | None = None,
        guard: SQLGuard | None = None,
        timeout_seconds: float = 5.0,
        *,
        conn: duckdb.DuckDBPyConnection | None = None,
        memory_limit: str = "256MB",
        threads: int = 2,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if threads <= 0:
            raise ValueError("threads must be positive")

        self.guard = guard or SQLGuard()
        self.timeout_seconds = float(timeout_seconds)
        self.memory_limit = memory_limit
        self.threads = int(threads)

        self._injected_conn: duckdb.DuckDBPyConnection | None = conn
        self._db_path: Path | None = None

        if isinstance(db_path, duckdb.DuckDBPyConnection):
            if self._injected_conn is not None:
                raise ValueError("Provide either db_path connection or conn, not both")
            self._injected_conn = db_path
        elif db_path is not None:
            if str(db_path) == ":memory:":
                raise ValueError(
                    "For in-memory databases, pass an open DuckDBPyConnection via conn= or db_path="
                )
            self._db_path = Path(db_path)

        if self._injected_conn is None and self._db_path is None:
            raise ValueError("Either db_path or conn must be provided")

    def execute(self, sql: str) -> ExecutionResult:
        """Validate SQL with the AST guard and execute it safely against DuckDB."""
        guard_result = self.guard.validate_and_sanitize(sql)
        if not guard_result.allowed or not guard_result.sanitized_sql:
            raise SQLGuardError(
                guard_result.reason or "SQL query rejected by guard.",
                violations=guard_result.violations,
            )

        sanitized_sql = guard_result.sanitized_sql
        owns_connection = self._injected_conn is None

        if owns_connection:
            assert self._db_path is not None
            active_conn = duckdb.connect(
                str(self._db_path),
                read_only=True,
                config={
                    "enable_external_access": False,
                    "memory_limit": self.memory_limit,
                    "threads": self.threads,
                },
            )
            active_conn.execute("SET lock_configuration = true")
        else:
            assert self._injected_conn is not None
            active_conn = self._injected_conn

        timed_out = threading.Event()

        def _interrupt_query() -> None:
            timed_out.set()
            try:
                active_conn.interrupt()
            except Exception:
                # Best-effort interrupt if the connection closed right before timer fired.
                pass

        timer = threading.Timer(self.timeout_seconds, _interrupt_query)
        timer.daemon = True

        started = time.perf_counter()
        timer.start()
        try:
            cursor = active_conn.execute(sanitized_sql)
            columns = [desc[0] for desc in (cursor.description or [])]
            raw_rows = cursor.fetchall()
        except duckdb.InterruptException as exc:
            if timed_out.is_set():
                raise QueryTimeoutError(
                    f"Query exceeded timeout of {self.timeout_seconds:.2f}s"
                ) from exc
            raise
        except duckdb.Error as exc:
            if timed_out.is_set():
                raise QueryTimeoutError(
                    f"Query exceeded timeout of {self.timeout_seconds:.2f}s"
                ) from exc
            raise
        finally:
            timer.cancel()
            if owns_connection:
                active_conn.close()

        if timed_out.is_set():
            raise QueryTimeoutError(f"Query exceeded timeout of {self.timeout_seconds:.2f}s")

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        rows = [list(row) for row in raw_rows]

        return ExecutionResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            execution_ms=elapsed_ms,
            sanitized_sql=sanitized_sql,
        )
