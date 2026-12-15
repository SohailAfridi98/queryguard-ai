"""End-to-end offline tests for unified AnalyticsService."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest

from queryguard.audit.audit_log import QueryAuditLog
from queryguard.config import Settings
from queryguard.db.executor import SafeSQLExecutor
from queryguard.db.introspect import SchemaCatalog, introspect_schema
from queryguard.db.seed import seed_database
from queryguard.db.session_manager import SessionNotFoundError, UploadSessionManager
from queryguard.guard.sql_guard import SQLGuard
from queryguard.llm.insight_synthesizer import InsightSynthesizer
from queryguard.pipeline.analytics_service import AnalyticsService
from queryguard.pipeline.query_pipeline import PipelineMode
from queryguard.semantic.layer import load_semantic_layer

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SEMANTIC_YAML_PATH = PROJECT_ROOT / "config" / "semantic_layer.yaml"


class _ScriptedGenerator:
    """Offline SQL generator returning scripted SQL responses by question substring."""

    def __init__(self, sql_by_keyword: dict[str, str], default_sql: str = "SELECT 1") -> None:
        self._sql_by_keyword = sql_by_keyword
        self._default_sql = default_sql
        self.seen_schemas: list[str] = []

    def generate_sql(self, question: str, schema: SchemaCatalog | str) -> str:
        schema_text = schema.to_prompt_text() if isinstance(schema, SchemaCatalog) else schema
        self.seen_schemas.append(schema_text)
        lowered = question.lower()
        for keyword, sql in self._sql_by_keyword.items():
            if keyword.lower() in lowered:
                return sql
        return self._default_sql

    def repair_sql(
        self,
        question: str,
        schema_context: str,
        failed_sql: str,
        error_message: str,
    ) -> str:
        del question, schema_context, error_message
        return failed_sql


@pytest.fixture
def enterprise_env() -> Iterator[dict[str, Any]]:
    conn = seed_database(":memory:", seed=42)
    assert isinstance(conn, duckdb.DuckDBPyConnection)
    catalog = introspect_schema(conn, sample_rows=2)
    executor = SafeSQLExecutor(conn=conn, guard=SQLGuard(max_rows=100), timeout_seconds=5.0)
    semantic_layer = load_semantic_layer(SEMANTIC_YAML_PATH)
    audit_log = QueryAuditLog(db_path=":memory:")
    session_manager = UploadSessionManager(max_file_size_mb=5, max_sessions=5, ttl_seconds=600)
    settings = Settings(_env_file=None, gemini_api_key=None)
    synthesizer = InsightSynthesizer(settings=settings)
    yield {
        "conn": conn,
        "catalog": catalog,
        "executor": executor,
        "semantic_layer": semantic_layer,
        "audit_log": audit_log,
        "session_manager": session_manager,
        "settings": settings,
        "synthesizer": synthesizer,
    }
    session_manager.close_all()
    audit_log.close()
    conn.close()


def test_analytics_service_enterprise_query_produces_chart_insight_and_audit(
    enterprise_env: dict[str, Any],
) -> None:
    generator = _ScriptedGenerator(
        {
            "mrr by region": (
                "SELECT c.region, ROUND(SUM(s.mrr_usd), 2) AS total_mrr "
                "FROM subscriptions s "
                "JOIN customers c ON s.customer_id = c.customer_id "
                "WHERE s.status = 'active' "
                "GROUP BY c.region "
                "ORDER BY total_mrr DESC"
            ),
            "drop": "DROP TABLE customers;",
        }
    )
    service = AnalyticsService(
        generator=generator,
        executor=enterprise_env["executor"],
        catalog=enterprise_env["catalog"],
        semantic_layer=enterprise_env["semantic_layer"],
        session_manager=enterprise_env["session_manager"],
        insight_synthesizer=enterprise_env["synthesizer"],
        audit_log=enterprise_env["audit_log"],
        settings=enterprise_env["settings"],
    )

    response = service.ask("Show active MRR by region", mode=PipelineMode.SELF_CORRECTING)

    assert response.success is True
    assert response.status == "success"
    assert response.session_id is None
    assert response.guard_blocked is False
    assert response.execution_result is not None
    assert response.execution_result.row_count >= 2
    assert "mrr" in response.matched_metrics

    assert response.chart_spec is not None
    assert response.chart_spec.chart_type == "bar"
    assert response.chart_spec.x_key == "region"
    assert response.chart_spec.y_keys == ["total_mrr"]

    assert response.insight is not None
    assert response.insight.mode == "deterministic_fallback"
    assert response.insight.row_count_referenced == response.execution_result.row_count

    # Guard-blocked query is also persisted in audit log
    blocked = service.ask("Please drop the customers table")
    assert blocked.success is False
    assert blocked.status == "blocked"
    assert blocked.guard_blocked is True
    assert blocked.guard_reason is not None
    assert blocked.chart_spec is None
    assert blocked.insight is None

    events = enterprise_env["audit_log"].list_events()
    assert len(events) == 2
    assert events[0].id == blocked.audit_id
    assert events[0].status == "blocked"
    assert events[1].id == response.audit_id
    assert events[1].status == "success"
    assert events[1].chart_type == "bar"
    assert "mrr" in events[1].matched_metrics


def test_analytics_service_uploaded_csv_session_isolated_with_empty_semantic_layer(
    enterprise_env: dict[str, Any],
) -> None:
    csv_bytes = (
        b"month,revenue_usd\n"
        b"2025-01,10000\n"
        b"2025-02,12500\n"
        b"2025-03,15000\n"
    )
    session_manager: UploadSessionManager = enterprise_env["session_manager"]
    session_info = session_manager.create_session("monthly_kpis.csv", csv_bytes)

    generator = _ScriptedGenerator(
        {
            "monthly revenue": (
                "SELECT month, revenue_usd FROM monthly_kpis ORDER BY month ASC"
            ),
            "delete": "DELETE FROM monthly_kpis;",
        }
    )
    service = AnalyticsService(
        generator=generator,
        executor=enterprise_env["executor"],
        catalog=enterprise_env["catalog"],
        semantic_layer=enterprise_env["semantic_layer"],
        session_manager=session_manager,
        insight_synthesizer=enterprise_env["synthesizer"],
        audit_log=enterprise_env["audit_log"],
        settings=enterprise_env["settings"],
    )

    response = service.ask(
        "Show monthly revenue trend",
        session_id=session_info.session_id,
    )

    assert response.success is True
    assert response.status == "success"
    assert response.session_id == session_info.session_id
    assert response.matched_metrics == []
    assert response.selected_tables == ["monthly_kpis"]
    assert response.total_tables == 1
    assert "CREATE TABLE monthly_kpis" in generator.seen_schemas[0]
    assert "Business Metric Definitions" not in generator.seen_schemas[0]

    assert response.chart_spec is not None
    assert response.chart_spec.chart_type == "line"
    assert response.chart_spec.x_key == "month"
    assert response.chart_spec.y_keys == ["revenue_usd"]

    assert response.insight is not None
    assert response.insight.mode == "deterministic_fallback"
    assert "15,000" in response.insight.summary

    # Guard still protects uploaded sessions
    blocked = service.ask(
        "Delete rows from monthly_kpis",
        session_id=session_info.session_id,
    )
    assert blocked.success is False
    assert blocked.status == "blocked"
    assert blocked.guard_blocked is True

    # Audit log captures session_id for both queries
    session_events = enterprise_env["audit_log"].list_events(session_id=session_info.session_id)
    assert len(session_events) == 2
    assert {e.status for e in session_events} == {"success", "blocked"}

    # Missing session raises SessionNotFoundError
    with pytest.raises(SessionNotFoundError):
        service.ask("Show monthly revenue", session_id="nonexistent-session-id")
