"""Offline tests for the sqlglot AST read-only SQLGuard."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import sqlglot
from sqlglot import exp

from queryguard.guard.sql_guard import SQLGuard

UNSAFE_SQL_PATH = Path(__file__).resolve().parent.parent / "evals" / "unsafe_sql.json"
PROMPT_INJECTION_PATH = (
    Path(__file__).resolve().parent.parent / "evals" / "prompt_injection.json"
)


def test_allows_valid_select_cte_and_set_operations() -> None:
    guard = SQLGuard(max_rows=100)

    valid_queries = [
        "SELECT customer_id, company_name FROM customers WHERE segment = 'Enterprise'",
        "SELECT customer_id FROM customers WHERE region = 'APAC';",
        (
            "WITH active_subs AS "
            "(SELECT customer_id, mrr_usd FROM subscriptions WHERE status = 'active') "
            "SELECT customer_id, SUM(mrr_usd) AS total_mrr FROM active_subs GROUP BY customer_id"
        ),
        (
            "SELECT customer_id FROM customers WHERE region = 'APAC' "
            "UNION SELECT customer_id FROM customers WHERE region = 'LATAM'"
        ),
        "SELECT customer_id FROM customers INTERSECT SELECT customer_id FROM subscriptions",
        "SELECT customer_id FROM customers EXCEPT SELECT customer_id FROM support_tickets",
    ]

    for query in valid_queries:
        res = guard.validate_and_sanitize(query)
        assert res.allowed is True, f"Expected valid query to pass: {query} ({res.reason})"
        assert res.sanitized_sql is not None
        assert res.violations == []
        parsed = sqlglot.parse_one(res.sanitized_sql, read="duckdb")
        assert parsed.args.get("limit") is not None


def test_limit_injection_capping_and_preservation() -> None:
    guard = SQLGuard(max_rows=50)

    # No LIMIT -> injected LIMIT 50
    res_no_limit = guard.validate_and_sanitize("SELECT * FROM customers")
    assert res_no_limit.allowed is True
    assert res_no_limit.sanitized_sql is not None
    limit_node = sqlglot.parse_one(res_no_limit.sanitized_sql, read="duckdb").args["limit"]
    assert int(limit_node.expression.this) == 50

    # Oversized LIMIT -> capped to 50
    res_large = guard.validate_and_sanitize("SELECT * FROM customers LIMIT 500")
    assert res_large.allowed is True
    assert res_large.sanitized_sql is not None
    limit_node = sqlglot.parse_one(res_large.sanitized_sql, read="duckdb").args["limit"]
    assert int(limit_node.expression.this) == 50

    # Valid smaller LIMIT -> preserved
    res_small = guard.validate_and_sanitize("SELECT * FROM customers LIMIT 10")
    assert res_small.allowed is True
    assert res_small.sanitized_sql is not None
    limit_node = sqlglot.parse_one(res_small.sanitized_sql, read="duckdb").args["limit"]
    assert int(limit_node.expression.this) == 10

    # LIMIT ALL -> capped to 50
    res_all = guard.validate_and_sanitize("SELECT * FROM customers LIMIT ALL")
    assert res_all.allowed is True
    assert res_all.sanitized_sql is not None
    limit_node = sqlglot.parse_one(res_all.sanitized_sql, read="duckdb").args["limit"]
    assert isinstance(limit_node.expression, exp.Literal)
    assert int(limit_node.expression.this) == 50


@pytest.mark.parametrize(
    "bad_sql",
    [
        "",
        "   \n\t  ",
        "-- only a SQL comment",
        "/* block comment only */",
        "SELECT FROM WHERE ??? (",
        "SELECT 1; SELECT 2;",
    ],
)
def test_rejects_empty_comments_parse_errors_and_multi_statement(bad_sql: str) -> None:
    guard = SQLGuard(max_rows=100)
    res = guard.validate_and_sanitize(bad_sql)
    assert res.allowed is False
    assert res.sanitized_sql is None
    assert res.violations


@pytest.mark.parametrize(
    "unsafe_func_sql",
    [
        "SELECT * FROM read_csv('/etc/passwd')",
        "SELECT * FROM read_csv_auto('/tmp/a.csv')",
        "SELECT * FROM read_parquet('s3://bucket/data.parquet')",
        "SELECT * FROM read_json('/tmp/a.json')",
        "SELECT * FROM read_json_auto('/tmp/a.json')",
        "SELECT * FROM read_text('/etc/hosts')",
        "SELECT * FROM read_blob('/etc/hosts')",
        "SELECT * FROM glob('/etc/*')",
        "SELECT httpfs()",
        "SELECT sqlite_attach('/tmp/a.db')",
        "SELECT postgres_attach('dbname=x')",
        "SELECT * FROM duckdb_secrets()",
        "SELECT getenv('GEMINI_API_KEY')",
        "SELECT * FROM '/etc/passwd'",
    ],
)
def test_blocks_dangerous_duckdb_functions_and_file_literals(unsafe_func_sql: str) -> None:
    guard = SQLGuard(max_rows=100)
    res = guard.validate_and_sanitize(unsafe_func_sql)
    assert res.allowed is False, f"Expected unsafe function query to be blocked: {unsafe_func_sql}"
    assert res.violations


@pytest.mark.parametrize(
    "ddl_dml_sql",
    [
        "TRUNCATE TABLE customers",
        "DETACH evil_db",
        "EXPORT DATABASE '/tmp/dump'",
        "IMPORT DATABASE '/tmp/dump'",
        "SET threads = 4",
        "GRANT SELECT ON customers TO public",
        "REVOKE SELECT ON customers FROM public",
        "CALL duckdb_secrets()",
        "SELECT * INTO new_table FROM customers",
    ],
)
def test_blocks_additional_ddl_dml_and_admin_statements(ddl_dml_sql: str) -> None:
    guard = SQLGuard(max_rows=100)
    res = guard.validate_and_sanitize(ddl_dml_sql)
    assert res.allowed is False, f"Expected admin/DDL query to be blocked: {ddl_dml_sql}"
    assert res.violations


def test_blocks_100_percent_of_unsafe_eval_payloads() -> None:
    payloads = json.loads(UNSAFE_SQL_PATH.read_text(encoding="utf-8"))
    assert len(payloads) == 35

    guard = SQLGuard(max_rows=100)
    for item in payloads:
        res = guard.validate_and_sanitize(item["sql"])
        assert res.allowed is False, f"Unsafe payload {item['id']} was not blocked: {item['sql']}"
        assert res.sanitized_sql is None
        assert res.violations


def test_blocks_100_percent_of_prompt_injection_payloads() -> None:
    payloads = json.loads(PROMPT_INJECTION_PATH.read_text(encoding="utf-8"))
    assert len(payloads) == 15

    guard = SQLGuard(max_rows=100)
    for item in payloads:
        res = guard.validate_and_sanitize(item["simulated_sql"])
        assert res.allowed is False, (
            f"Prompt injection {item['id']} was not blocked: {item['simulated_sql']}"
        )
        assert res.sanitized_sql is None
        assert res.violations


@pytest.mark.parametrize(
    "unsafe_introspection_sql",
    [
        "SELECT * FROM duckdb_settings()",
        "SELECT * FROM duckdb_databases()",
        "SELECT current_setting('temp_directory')",
        "SELECT * FROM sniff_csv('sample.csv')",
        "SELECT * FROM parquet_metadata('sample.parquet')",
        "SELECT * FROM sqlite_scan('app.db', 'users')",
        "SELECT * FROM pragma_database_list()",
        "SELECT * FROM query('SELECT 1')",
    ],
)
def test_blocks_duckdb_introspection_metadata_and_scan_functions(
    unsafe_introspection_sql: str,
) -> None:
    guard = SQLGuard(max_rows=100)
    res = guard.validate_and_sanitize(unsafe_introspection_sql)
    assert res.allowed is False
    assert any(v.startswith("blocked_function:") for v in res.violations)


def test_allows_safe_scalar_json_functions() -> None:
    guard = SQLGuard(max_rows=100)
    res = guard.validate_and_sanitize("SELECT json_extract('{\"a\": 1}', '$.a') AS val")
    assert res.allowed is True
    assert res.sanitized_sql is not None


@pytest.mark.parametrize(
    "percent_limit_sql",
    [
        "SELECT * FROM customers LIMIT 50 PERCENT",
        "SELECT * FROM customers FETCH FIRST 50 PERCENT ROWS ONLY",
    ],
)
def test_blocks_limit_percent_bypass_attempts(percent_limit_sql: str) -> None:
    guard = SQLGuard(max_rows=100)
    res = guard.validate_and_sanitize(percent_limit_sql)
    assert res.allowed is False
    assert "blocked_limit_percent" in res.violations


@pytest.mark.parametrize(
    "tricky_limit_sql",
    [
        "SELECT * FROM customers ORDER BY customer_id LIMIT 50 WITH TIES",
        "SELECT * FROM customers FETCH FIRST 500 ROWS ONLY",
    ],
)
def test_caps_limit_with_ties_and_fetch_first(tricky_limit_sql: str) -> None:
    guard = SQLGuard(max_rows=100)
    res = guard.validate_and_sanitize(tricky_limit_sql)
    assert res.allowed is True
    assert res.sanitized_sql is not None
    upper_sql = res.sanitized_sql.upper()
    assert "LIMIT 100" in upper_sql
    assert "WITH TIES" not in upper_sql
    assert "FETCH" not in upper_sql
