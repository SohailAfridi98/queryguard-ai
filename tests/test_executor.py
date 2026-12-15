"""Offline tests for SafeSQLExecutor: safe execution, guard rejection, read-only, and timeout."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from queryguard.db.executor import ExecutionResult, QueryTimeoutError, SafeSQLExecutor
from queryguard.db.seed import seed_database
from queryguard.guard.sql_guard import GuardResult, SQLGuard, SQLGuardError


def test_executor_runs_valid_query_in_memory_and_enforces_limit() -> None:
    conn = seed_database(":memory:", seed=42)
    assert isinstance(conn, duckdb.DuckDBPyConnection)

    try:
        executor = SafeSQLExecutor(conn=conn, guard=SQLGuard(max_rows=15), timeout_seconds=5.0)
        result = executor.execute(
            "SELECT customer_id, company_name FROM customers ORDER BY customer_id"
        )

        assert isinstance(result, ExecutionResult)
        assert result.columns == ["customer_id", "company_name"]
        assert result.row_count == 15
        assert len(result.rows) == 15
        assert result.execution_ms >= 0.0
        assert "LIMIT 15" in result.sanitized_sql.upper()
    finally:
        conn.close()


def test_executor_rejects_unsafe_sql_with_typed_error() -> None:
    conn = seed_database(":memory:", seed=42)
    assert isinstance(conn, duckdb.DuckDBPyConnection)

    try:
        executor = SafeSQLExecutor(conn=conn, guard=SQLGuard(max_rows=100))
        with pytest.raises(SQLGuardError) as exc_info:
            executor.execute("DROP TABLE customers")
        assert exc_info.value.violations
    finally:
        conn.close()


def test_executor_opens_file_backed_db_in_read_only_mode(tmp_path: Path) -> None:
    db_file = tmp_path / "readonly_test.duckdb"
    seed_database(db_file, seed=42, overwrite=True)

    executor = SafeSQLExecutor(db_file, guard=SQLGuard(max_rows=10), timeout_seconds=5.0)
    res = executor.execute("SELECT COUNT(*) AS n FROM customers")
    assert res.columns == ["n"]
    assert res.rows == [[120]]

    # Defense-in-depth: even if a permissive stub guard allowed a write statement,
    # DuckDB's read_only=True connection rejects writes at the database engine layer.
    class _PermissiveStubGuard(SQLGuard):
        def validate_and_sanitize(self, sql: str) -> GuardResult:
            return GuardResult(allowed=True, sanitized_sql=sql)

    ro_executor = SafeSQLExecutor(db_file, guard=_PermissiveStubGuard(), timeout_seconds=5.0)
    with pytest.raises(duckdb.Error):
        ro_executor.execute("CREATE TABLE should_fail (x INT)")


def test_executor_enforces_query_timeout() -> None:
    conn = duckdb.connect(":memory:")
    try:
        executor = SafeSQLExecutor(
            conn=conn,
            guard=SQLGuard(max_rows=10),
            timeout_seconds=0.05,
        )
        # Deliberately expensive cross-join aggregation that runs for seconds without interrupt.
        slow_sql = (
            "SELECT SUM(a.range * b.range) "
            "FROM range(30000) a CROSS JOIN range(30000) b"
        )
        with pytest.raises(QueryTimeoutError):
            executor.execute(slow_sql)
    finally:
        conn.close()
