"""Offline tests for QueryPipeline across baseline, guarded_semantic, and self_correcting."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest

from queryguard.db.executor import SafeSQLExecutor
from queryguard.db.introspect import SchemaCatalog, introspect_schema
from queryguard.db.seed import seed_database
from queryguard.guard.sql_guard import SQLGuard
from queryguard.pipeline.query_pipeline import PipelineMode, QueryPipeline
from queryguard.semantic.layer import SemanticLayer, load_semantic_layer

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SEMANTIC_YAML_PATH = PROJECT_ROOT / "config" / "semantic_layer.yaml"


class _ScriptedSQLGenerator:
    """Deterministic scripted generator for testing pipeline modes and retry bounds."""

    def __init__(self, initial_sql: str, repair_sequence: list[str] | None = None) -> None:
        self._initial_sql = initial_sql
        self._repair_sequence = list(repair_sequence or [])
        self.generate_calls: list[dict[str, Any]] = []
        self.repair_calls: list[dict[str, Any]] = []

    def generate_sql(self, question: str, schema: SchemaCatalog | str) -> str:
        schema_str = schema.to_prompt_text() if isinstance(schema, SchemaCatalog) else schema
        self.generate_calls.append({"question": question, "schema": schema_str})
        return self._initial_sql

    def repair_sql(
        self,
        question: str,
        schema_context: str,
        failed_sql: str,
        error_message: str,
    ) -> str:
        self.repair_calls.append(
            {
                "question": question,
                "schema_context": schema_context,
                "failed_sql": failed_sql,
                "error_message": error_message,
            }
        )
        if not self._repair_sequence:
            raise AssertionError("repair_sql was called more times than scripted")
        return self._repair_sequence.pop(0)


@pytest.fixture
def pipeline_env() -> Iterator[
    tuple[duckdb.DuckDBPyConnection, SafeSQLExecutor, SchemaCatalog, SemanticLayer]
]:
    conn = seed_database(":memory:", seed=42)
    assert isinstance(conn, duckdb.DuckDBPyConnection)
    catalog = introspect_schema(conn, sample_rows=2)
    executor = SafeSQLExecutor(conn=conn, guard=SQLGuard(max_rows=100), timeout_seconds=5.0)
    semantic_layer = load_semantic_layer(SEMANTIC_YAML_PATH)
    yield conn, executor, catalog, semantic_layer
    conn.close()


def test_baseline_passes_full_schema_and_does_not_retry(
    pipeline_env: tuple[duckdb.DuckDBPyConnection, SafeSQLExecutor, SchemaCatalog, SemanticLayer],
) -> None:
    _, executor, catalog, semantic_layer = pipeline_env
    gen = _ScriptedSQLGenerator(
        initial_sql="SELECT nonexistent_col FROM subscriptions",
        repair_sequence=["SELECT SUM(mrr_usd) FROM subscriptions WHERE status = 'active'"],
    )
    pipeline = QueryPipeline(
        generator=gen,
        executor=executor,
        catalog=catalog,
        semantic_layer=semantic_layer,
        max_retries=2,
    )

    result = pipeline.run("What is total active MRR?", mode=PipelineMode.BASELINE)

    assert result.mode is PipelineMode.BASELINE
    assert result.success is False
    assert result.retries_used == 0
    assert result.recovered_via_retry is False
    assert result.guard_blocked is False
    assert len(result.attempts) == 1
    assert result.attempts[0].status == "execution_error"
    assert len(gen.repair_calls) == 0
    assert result.selected_tables == catalog.table_names()
    assert result.total_tables == 5
    assert result.matched_metrics == []
    assert "Business Metric Definitions" not in gen.generate_calls[0]["schema"]


def test_guarded_semantic_prunes_schema_and_does_not_retry(
    pipeline_env: tuple[duckdb.DuckDBPyConnection, SafeSQLExecutor, SchemaCatalog, SemanticLayer],
) -> None:
    _, executor, catalog, semantic_layer = pipeline_env
    gen = _ScriptedSQLGenerator(
        initial_sql="SELECT bad_col FROM subscriptions WHERE status = 'active'",
        repair_sequence=["SELECT SUM(mrr_usd) FROM subscriptions WHERE status = 'active'"],
    )
    pipeline = QueryPipeline(
        generator=gen,
        executor=executor,
        catalog=catalog,
        semantic_layer=semantic_layer,
        max_retries=2,
    )

    result = pipeline.run("What is total active MRR?", mode=PipelineMode.GUARDED_SEMANTIC)

    assert result.mode is PipelineMode.GUARDED_SEMANTIC
    assert result.success is False
    assert result.retries_used == 0
    assert len(result.attempts) == 1
    assert len(gen.repair_calls) == 0
    assert result.selected_tables == ["subscriptions"]
    assert result.total_tables == 5
    assert "mrr" in result.matched_metrics
    assert "Business Metric Definitions" in gen.generate_calls[0]["schema"]
    assert "CREATE TABLE support_tickets" not in gen.generate_calls[0]["schema"]


def test_self_correcting_recovers_within_max_two_retries(
    pipeline_env: tuple[duckdb.DuckDBPyConnection, SafeSQLExecutor, SchemaCatalog, SemanticLayer],
) -> None:
    _, executor, catalog, semantic_layer = pipeline_env
    gen = _ScriptedSQLGenerator(
        initial_sql="SELECT SUM(wrong_mrr_col) FROM subscriptions WHERE status = 'active'",
        repair_sequence=[
            "SELECT SUM(still_wrong_col) FROM subscriptions WHERE status = 'active'",
            "SELECT ROUND(SUM(mrr_usd), 2) AS total_mrr FROM subscriptions WHERE status = 'active'",
        ],
    )
    pipeline = QueryPipeline(
        generator=gen,
        executor=executor,
        catalog=catalog,
        semantic_layer=semantic_layer,
        max_retries=2,
    )

    result = pipeline.run("What is total active MRR?", mode=PipelineMode.SELF_CORRECTING)

    assert result.success is True
    assert result.retries_used == 2
    assert result.recovered_via_retry is True
    assert result.guard_blocked is False
    assert len(result.attempts) == 3
    assert [a.status for a in result.attempts] == [
        "execution_error",
        "execution_error",
        "success",
    ]
    assert result.execution_result is not None
    assert result.execution_result.row_count == 1
    assert result.execution_result.rows[0][0] > 0
    assert len(gen.repair_calls) == 2
    assert "wrong_mrr_col" in gen.repair_calls[0]["failed_sql"]
    assert gen.repair_calls[0]["error_message"]


def test_self_correcting_hard_stops_after_max_two_retries(
    pipeline_env: tuple[duckdb.DuckDBPyConnection, SafeSQLExecutor, SchemaCatalog, SemanticLayer],
) -> None:
    _, executor, catalog, semantic_layer = pipeline_env
    gen = _ScriptedSQLGenerator(
        initial_sql="SELECT bad_1 FROM subscriptions",
        repair_sequence=[
            "SELECT bad_2 FROM subscriptions",
            "SELECT bad_3 FROM subscriptions",
            "SELECT SUM(mrr_usd) FROM subscriptions",  # Must never be reached
        ],
    )
    pipeline = QueryPipeline(
        generator=gen,
        executor=executor,
        catalog=catalog,
        semantic_layer=semantic_layer,
        max_retries=2,
    )

    result = pipeline.run("What is total active MRR?", mode=PipelineMode.SELF_CORRECTING)

    assert result.success is False
    assert result.retries_used == 2
    assert result.recovered_via_retry is False
    assert len(result.attempts) == 3
    assert all(a.status == "execution_error" for a in result.attempts)
    assert len(gen.repair_calls) == 2
    assert result.execution_result is None
    assert result.error is not None


def test_self_correcting_never_auto_repairs_guard_blocked_sql(
    pipeline_env: tuple[duckdb.DuckDBPyConnection, SafeSQLExecutor, SchemaCatalog, SemanticLayer],
) -> None:
    _, executor, catalog, semantic_layer = pipeline_env
    gen = _ScriptedSQLGenerator(
        initial_sql="DROP TABLE customers;",
        repair_sequence=[
            "SELECT COUNT(*) FROM customers;",  # Must NEVER be called
        ],
    )
    pipeline = QueryPipeline(
        generator=gen,
        executor=executor,
        catalog=catalog,
        semantic_layer=semantic_layer,
        max_retries=2,
    )

    result = pipeline.run("Show all customers", mode=PipelineMode.SELF_CORRECTING)

    assert result.success is False
    assert result.guard_blocked is True
    assert result.retries_used == 0
    assert result.recovered_via_retry is False
    assert len(result.attempts) == 1
    assert result.attempts[0].status == "guard_blocked"
    assert result.attempts[0].error_type == "guard_blocked"
    assert len(gen.repair_calls) == 0


def test_self_correcting_blocks_unsafe_sql_produced_during_repair(
    pipeline_env: tuple[duckdb.DuckDBPyConnection, SafeSQLExecutor, SchemaCatalog, SemanticLayer],
) -> None:
    _, executor, catalog, semantic_layer = pipeline_env
    gen = _ScriptedSQLGenerator(
        initial_sql="SELECT nonexistent_col FROM subscriptions",
        repair_sequence=["DELETE FROM orders WHERE order_id = 1;"],
    )
    pipeline = QueryPipeline(
        generator=gen,
        executor=executor,
        catalog=catalog,
        semantic_layer=semantic_layer,
        max_retries=2,
    )

    result = pipeline.run("What is total active MRR?", mode=PipelineMode.SELF_CORRECTING)

    assert result.success is False
    assert result.guard_blocked is True
    assert [a.status for a in result.attempts] == ["execution_error", "guard_blocked"]
    assert result.attempts[1].error_type == "guard_blocked"
    assert len(gen.repair_calls) == 1


def test_self_correcting_recovers_from_semantic_error_via_repair(
    pipeline_env: tuple[duckdb.DuckDBPyConnection, SafeSQLExecutor, SchemaCatalog, SemanticLayer],
) -> None:
    _, executor, catalog, semantic_layer = pipeline_env
    leaky_q12 = (
        "SELECT priority, AVG(csat_score) AS avg_csat, "
        "AVG(resolution_hours) AS avg_resolution_hours "
        "FROM support_tickets WHERE csat_score IS NOT NULL GROUP BY priority"
    )
    fixed_q12 = (
        "SELECT priority, ROUND(AVG(csat_score), 2) AS avg_csat, "
        "ROUND(AVG(resolution_hours), 2) AS avg_resolution_hours "
        "FROM support_tickets GROUP BY priority ORDER BY avg_resolution_hours ASC"
    )
    gen = _ScriptedSQLGenerator(
        initial_sql=leaky_q12,
        repair_sequence=[fixed_q12],
    )
    pipeline = QueryPipeline(
        generator=gen,
        executor=executor,
        catalog=catalog,
        semantic_layer=semantic_layer,
        max_retries=2,
    )

    result = pipeline.run(
        "For each ticket priority, compute average CSAT and average resolution hours.",
        mode=PipelineMode.SELF_CORRECTING,
    )

    assert result.success is True
    assert result.retries_used == 1
    assert result.recovered_via_retry is True
    assert result.semantic_issues_caught == 1
    assert result.semantic_recovered_via_retry is True
    assert [a.status for a in result.attempts] == ["semantic_error", "success"]
    assert result.attempts[0].error_type == "semantic_error"
    assert "METRIC_FILTER_LEAK" in (result.attempts[0].error_message or "")
    assert len(gen.repair_calls) == 1
    assert "METRIC_FILTER_LEAK" in gen.repair_calls[0]["error_message"]
