"""Offline tests for isolated ad-hoc CSV/Parquet UploadSessionManager."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from queryguard.db.session_manager import (
    SessionNotFoundError,
    UploadSessionManager,
    UploadValidationError,
    sanitize_table_name,
)
from queryguard.guard.sql_guard import SQLGuard, SQLGuardError

SAMPLE_CSV = b"region,revenue,orders\nNA,1200.5,10\nEMEA,950.0,8\nAPAC,600.25,5\n"


def _build_sample_parquet_bytes(tmp_path: Path) -> bytes:
    parquet_path = tmp_path / "fixture.parquet"
    conn = duckdb.connect(":memory:")
    try:
        escaped = str(parquet_path).replace("'", "''")
        conn.execute(
            f"""
            COPY (
                SELECT 'Enterprise' AS segment, 42000.0 AS arr
                UNION ALL
                SELECT 'SMB' AS segment, 12500.5 AS arr
            ) TO '{escaped}' (FORMAT PARQUET)
            """
        )
    finally:
        conn.close()
    return parquet_path.read_bytes()


def test_sanitize_table_name_enforces_safe_identifier() -> None:
    pattern = re.compile(r"^[a-z][a-z0-9_]{0,62}$")

    cases = {
        "Q1 Sales Report.csv": "q1_sales_report",
        "2025-revenue-data.CSV": "t_2025_revenue_data",
        "select.csv": "t_select",
        "---.csv": "t_uploaded_data",
        "../nested/path/My File (Final)!.parquet": "my_file_final",
        f"{'a' * 80}.csv": "a" * 63,
    }
    for raw_name, expected in cases.items():
        cleaned = sanitize_table_name(raw_name)
        assert cleaned == expected
        assert pattern.match(cleaned)


def test_csv_and_parquet_upload_isolated_from_enterprise_db(tmp_path: Path) -> None:
    manager = UploadSessionManager(max_file_size_mb=5, max_sessions=10, ttl_seconds=600)
    try:
        csv_info = manager.create_session("2025 Sales.CSV", SAMPLE_CSV)
        assert csv_info.table_name == "t_2025_sales"
        assert csv_info.row_count == 3
        assert [c.name for c in csv_info.columns] == ["region", "revenue", "orders"]
        assert csv_info.schema_catalog.table_names() == ["t_2025_sales"]

        csv_session = manager.get_session(csv_info.session_id)
        executor = csv_session.create_executor(guard=SQLGuard(max_rows=50), timeout_seconds=5.0)

        res = executor.execute("SELECT region, revenue FROM t_2025_sales ORDER BY revenue DESC")
        assert res.row_count == 3
        assert res.rows[0] == ["NA", 1200.5]

        # Isolation check: enterprise tables (e.g. customers, subscriptions) do NOT exist here
        with pytest.raises(duckdb.CatalogException):
            executor.execute("SELECT * FROM customers")

        # Parquet upload
        parquet_bytes = _build_sample_parquet_bytes(tmp_path)
        pq_info = manager.create_session("segments.PARQUET", parquet_bytes)
        assert pq_info.table_name == "segments"
        assert pq_info.row_count == 2

        pq_session = manager.get_session(pq_info.session_id)
        pq_executor = pq_session.create_executor(guard=SQLGuard(max_rows=50))
        pq_res = pq_executor.execute("SELECT segment, arr FROM segments ORDER BY arr DESC")
        assert pq_res.rows == [["Enterprise", 42000.0], ["SMB", 12500.5]]

        # Cross-session isolation: Parquet session cannot see CSV session's table
        with pytest.raises(duckdb.CatalogException):
            pq_executor.execute("SELECT * FROM t_2025_sales")
    finally:
        manager.close_all()


def test_sql_guard_blocks_ddl_dml_and_file_reads_on_uploaded_session() -> None:
    manager = UploadSessionManager()
    try:
        info = manager.create_session("sales.csv", SAMPLE_CSV)
        session = manager.get_session(info.session_id)
        executor = session.create_executor(guard=SQLGuard(max_rows=50))

        for unsafe_sql in (
            "DROP TABLE sales",
            "DELETE FROM sales WHERE region = 'NA'",
            "INSERT INTO sales VALUES ('LATAM', 100.0, 1)",
            "UPDATE sales SET revenue = 0",
            "SELECT * FROM read_csv_auto('/etc/passwd')",
        ):
            with pytest.raises(SQLGuardError):
                executor.execute(unsafe_sql)

        # Data remains completely intact
        check = executor.execute("SELECT COUNT(*) FROM sales")
        assert check.rows == [[3]]
    finally:
        manager.close_all()


def test_upload_validation_rejects_bad_extensions_empty_and_oversize() -> None:
    manager = UploadSessionManager(max_file_size_mb=1)
    try:
        with pytest.raises(UploadValidationError, match="extension"):
            manager.create_session("notes.txt", b"hello")

        with pytest.raises(UploadValidationError, match="extension"):
            manager.create_session("dump.duckdb", b"binary")

        with pytest.raises(UploadValidationError, match="empty"):
            manager.create_session("empty.csv", b"")

        oversize = b"a" * (1 * 1024 * 1024 + 1)
        with pytest.raises(UploadValidationError, match="maximum allowed size"):
            manager.create_session("huge.csv", oversize)
    finally:
        manager.close_all()


def test_ttl_eviction_max_sessions_and_delete() -> None:
    current_time = [datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)]
    manager = UploadSessionManager(
        max_file_size_mb=5,
        max_sessions=2,
        ttl_seconds=60,
        clock=lambda: current_time[0],
    )
    try:
        s1 = manager.create_session("one.csv", SAMPLE_CSV)
        s2 = manager.create_session("two.csv", SAMPLE_CSV)
        assert len(manager.list_sessions()) == 2

        # Creating a 3rd session evicts oldest (s1)
        s3 = manager.create_session("three.csv", SAMPLE_CSV)
        active_ids = [s.session_id for s in manager.list_sessions()]
        assert active_ids == [s2.session_id, s3.session_id]
        with pytest.raises(SessionNotFoundError):
            manager.get_session(s1.session_id)

        # Explicit delete
        assert manager.delete_session(s2.session_id) is True
        assert manager.delete_session(s2.session_id) is False
        assert [s.session_id for s in manager.list_sessions()] == [s3.session_id]

        # Advance clock past TTL -> s3 expires
        current_time[0] = current_time[0] + timedelta(seconds=61)
        assert manager.list_sessions() == []
        with pytest.raises(SessionNotFoundError):
            manager.get_session(s3.session_id)
    finally:
        manager.close_all()


def test_lru_eviction_keeps_recently_accessed_session() -> None:
    current_time = [datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)]
    manager = UploadSessionManager(
        max_file_size_mb=5,
        max_sessions=2,
        ttl_seconds=600,
        clock=lambda: current_time[0],
    )
    try:
        s1 = manager.create_session("one.csv", SAMPLE_CSV)
        s2 = manager.create_session("two.csv", SAMPLE_CSV)

        # Access s1 so s2 becomes the least-recently-used session
        current_time[0] = current_time[0] + timedelta(seconds=10)
        assert manager.get_session(s1.session_id).session_id == s1.session_id

        # Creating s3 evicts s2 (LRU) while keeping s1 active
        s3 = manager.create_session("three.csv", SAMPLE_CSV)
        assert [s.session_id for s in manager.list_sessions()] == [s1.session_id, s3.session_id]
        with pytest.raises(SessionNotFoundError):
            manager.get_session(s2.session_id)
    finally:
        manager.close_all()


def test_uploaded_session_locks_external_access_and_config_at_engine_level() -> None:
    manager = UploadSessionManager()
    try:
        info = manager.create_session("sales.csv", SAMPLE_CSV)
        session = manager.get_session(info.session_id)

        # Even bypassing SQLGuard, DuckDB itself blocks external access and config mutation
        with pytest.raises(duckdb.PermissionException):
            session.conn.execute("SELECT * FROM read_csv_auto('nonexistent.csv')")

        with pytest.raises(duckdb.InvalidInputException):
            session.conn.execute("SET enable_external_access = true")
    finally:
        manager.close_all()
