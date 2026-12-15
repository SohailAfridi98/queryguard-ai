"""Offline tests for deterministic DuckDB seeding, schema introspection, and Phase 1 config."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from queryguard.config import Settings
from queryguard.db.introspect import SchemaCatalog, introspect_schema
from queryguard.db.seed import main as seed_main
from queryguard.db.seed import seed_database


def test_phase1_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "DUCKDB_PATH",
        "SQL_MAX_ROWS",
        "SQL_TIMEOUT_SECONDS",
        "GEMINI_MODEL",
        "GEMINI_MAX_RETRIES",
        "GEMINI_RETRY_BASE_DELAY",
    ):
        monkeypatch.delenv(var, raising=False)

    settings = Settings(_env_file=None)
    assert settings.duckdb_path == "data/queryguard.duckdb"
    assert settings.sql_max_rows == 100
    assert settings.sql_timeout_seconds == 5.0
    assert settings.gemini_model == "gemini-3.5-flash-lite"
    assert settings.gemini_max_retries == 3
    assert settings.gemini_retry_base_delay == 1.0


def test_seed_database_is_deterministic_and_complete() -> None:
    conn_a = seed_database(":memory:", seed=42)
    conn_b = seed_database(":memory:", seed=42)
    assert isinstance(conn_a, duckdb.DuckDBPyConnection)
    assert isinstance(conn_b, duckdb.DuckDBPyConnection)

    try:
        expected_counts = {
            "customers": 120,
            "products": 20,
            "subscriptions": 150,
            "orders": 600,
            "support_tickets": 250,
        }
        for table, expected_count in expected_counts.items():
            rows_a = conn_a.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            rows_b = conn_b.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            assert len(rows_a) == expected_count
            assert rows_a == rows_b

        # Verify date coverage across 2024, 2025, and 2026
        order_years = {
            row[0]
            for row in conn_a.execute(
                "SELECT DISTINCT EXTRACT(YEAR FROM order_date)::INTEGER FROM orders"
            ).fetchall()
        }
        assert order_years == {2024, 2025, 2026}

        # Verify realistic NULLs exist in csat_score and end_date
        null_csat = conn_a.execute(
            "SELECT COUNT(*) FROM support_tickets WHERE csat_score IS NULL"
        ).fetchone()[0]
        non_null_csat = conn_a.execute(
            "SELECT COUNT(*) FROM support_tickets WHERE csat_score IS NOT NULL"
        ).fetchone()[0]
        assert null_csat > 0
        assert non_null_csat > 0

        null_end = conn_a.execute(
            "SELECT COUNT(*) FROM subscriptions WHERE end_date IS NULL"
        ).fetchone()[0]
        non_null_end = conn_a.execute(
            "SELECT COUNT(*) FROM subscriptions WHERE end_date IS NOT NULL"
        ).fetchone()[0]
        assert null_end > 0
        assert non_null_end > 0

        # Verify net_amount arithmetic consistency
        bad_net = conn_a.execute(
            "SELECT COUNT(*) FROM orders "
            "WHERE ABS(net_amount - (gross_amount - discount_amount)) > 0.01"
        ).fetchone()[0]
        assert bad_net == 0
    finally:
        conn_a.close()
        conn_b.close()


def test_seed_database_file_persistence_and_cli(tmp_path: Path) -> None:
    db_file = tmp_path / "subdir" / "queryguard.duckdb"
    result = seed_database(db_file, seed=42, overwrite=False)
    assert result == db_file
    assert db_file.exists()

    # Overwrite=False preserves existing file untouched
    mtime_before = db_file.stat().st_mtime_ns
    seed_database(db_file, seed=99, overwrite=False)
    assert db_file.stat().st_mtime_ns == mtime_before

    # CLI entrypoint recreates file cleanly
    exit_code = seed_main(["--db-path", str(db_file), "--seed", "42"])
    assert exit_code == 0

    conn = duckdb.connect(str(db_file), read_only=True)
    try:
        count = conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        assert count == 120
    finally:
        conn.close()


def test_introspect_schema_and_prompt_text() -> None:
    conn = seed_database(":memory:", seed=42)
    assert isinstance(conn, duckdb.DuckDBPyConnection)

    try:
        catalog = introspect_schema(conn, sample_rows=2)
        assert isinstance(catalog, SchemaCatalog)
        assert catalog.table_names() == [
            "customers",
            "orders",
            "products",
            "subscriptions",
            "support_tickets",
        ]

        customers = catalog.get_table("customers")
        assert customers is not None
        assert customers.row_count == 120
        assert len(customers.sample_rows) == 2
        segment_col = next(c for c in customers.columns if c.name == "segment")
        assert set(segment_col.sample_values) == {"Enterprise", "Mid-Market", "SMB"}

        prompt_text = catalog.to_prompt_text()
        assert "CREATE TABLE customers" in prompt_text
        assert "CREATE TABLE orders" in prompt_text
        assert "(120 rows)" in prompt_text
        assert "'North America'" in prompt_text
        assert "'completed'" in prompt_text

        no_sample_catalog = introspect_schema(conn, sample_rows=0)
        for table in no_sample_catalog.tables:
            assert table.sample_rows == []
            assert all(col.sample_values == [] for col in table.columns)
    finally:
        conn.close()
