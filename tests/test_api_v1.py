"""100% offline FastAPI /api/v1/* integration tests using TestClient."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from queryguard.api.routes import (
    get_analytics_service,
    get_audit_log,
    get_schema_catalog,
    get_semantic_layer,
    get_session_manager,
    get_sql_guard,
)
from queryguard.audit.audit_log import QueryAuditLog
from queryguard.config import Settings
from queryguard.db.executor import SafeSQLExecutor
from queryguard.db.introspect import SchemaCatalog, introspect_schema
from queryguard.db.seed import seed_database
from queryguard.db.session_manager import UploadSessionManager
from queryguard.guard.sql_guard import SQLGuard
from queryguard.llm.insight_synthesizer import InsightSynthesizer
from queryguard.main import create_app
from queryguard.pipeline.analytics_service import AnalyticsService
from queryguard.semantic.layer import load_semantic_layer

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SEMANTIC_YAML_PATH = PROJECT_ROOT / "config" / "semantic_layer.yaml"


class _MockSQLGenerator:
    """Deterministic offline SQL generator for API integration testing."""

    def generate_sql(self, question: str, schema: SchemaCatalog | str) -> str:
        del schema
        lowered = question.lower()
        if "drop" in lowered:
            return "DROP TABLE customers;"
        if "monthly revenue" in lowered:
            return "SELECT month, revenue_usd FROM sales_upload ORDER BY month ASC"
        if "mrr by region" in lowered:
            return (
                "SELECT c.region, ROUND(SUM(s.mrr_usd), 2) AS total_mrr "
                "FROM subscriptions s "
                "JOIN customers c ON s.customer_id = c.customer_id "
                "WHERE s.status = 'active' "
                "GROUP BY c.region "
                "ORDER BY total_mrr DESC"
            )
        return "SELECT COUNT(*) AS customer_count FROM customers"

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
def api_client() -> Iterator[TestClient]:
    conn = seed_database(":memory:", seed=42)
    assert isinstance(conn, duckdb.DuckDBPyConnection)
    catalog = introspect_schema(conn, sample_rows=2)
    semantic_layer = load_semantic_layer(SEMANTIC_YAML_PATH)
    sql_guard = SQLGuard(max_rows=100)
    executor = SafeSQLExecutor(conn=conn, guard=sql_guard, timeout_seconds=5.0)
    session_manager = UploadSessionManager(max_file_size_mb=1, max_sessions=5, ttl_seconds=600)
    audit_log = QueryAuditLog(db_path=":memory:")
    settings = Settings(_env_file=None, gemini_api_key=None)
    synthesizer = InsightSynthesizer(settings=settings)
    service = AnalyticsService(
        generator=_MockSQLGenerator(),
        executor=executor,
        catalog=catalog,
        semantic_layer=semantic_layer,
        session_manager=session_manager,
        insight_synthesizer=synthesizer,
        audit_log=audit_log,
        settings=settings,
    )

    test_app = create_app(settings=settings, initialize_state=False)
    test_app.dependency_overrides[get_analytics_service] = lambda: service
    test_app.dependency_overrides[get_session_manager] = lambda: session_manager
    test_app.dependency_overrides[get_sql_guard] = lambda: sql_guard
    test_app.dependency_overrides[get_audit_log] = lambda: audit_log
    test_app.dependency_overrides[get_schema_catalog] = lambda: catalog
    test_app.dependency_overrides[get_semantic_layer] = lambda: semantic_layer

    try:
        with TestClient(test_app) as client:
            yield client
    finally:
        session_manager.close_all()
        audit_log.close()
        conn.close()


def test_schema_endpoint_returns_enterprise_tables_and_metrics(api_client: TestClient) -> None:
    resp = api_client.get("/api/v1/schema")
    assert resp.status_code == 200
    body = resp.json()
    assert body["source"] == "enterprise"
    assert body["session_id"] is None
    table_names = [t["name"] for t in body["schema_catalog"]["tables"]]
    assert set(table_names) == {
        "customers",
        "orders",
        "products",
        "subscriptions",
        "support_tickets",
    }
    metric_names = [m["name"] for m in body["metrics"]]
    assert "mrr" in metric_names
    assert len(metric_names) == 10


def test_sql_validate_allows_select_with_limit_and_blocks_unsafe_sql(
    api_client: TestClient,
) -> None:
    ok_resp = api_client.post(
        "/api/v1/sql/validate",
        json={"sql": "SELECT company_name, region FROM customers"},
    )
    assert ok_resp.status_code == 200
    ok_body = ok_resp.json()
    assert ok_body["allowed"] is True
    assert "LIMIT 100" in ok_body["sanitized_sql"]
    assert ok_body["violations"] == []

    for unsafe_sql in (
        "DROP TABLE customers",
        "SELECT * FROM read_csv('/etc/passwd')",
        "SELECT 1; DELETE FROM orders",
    ):
        bad_resp = api_client.post("/api/v1/sql/validate", json={"sql": unsafe_sql})
        assert bad_resp.status_code == 200
        bad_body = bad_resp.json()
        assert bad_body["allowed"] is False
        assert len(bad_body["violations"]) >= 1


def test_query_enterprise_success_guard_block_validation_and_audit(
    api_client: TestClient,
) -> None:
    # Blank question -> HTTP 422
    blank_resp = api_client.post("/api/v1/query", json={"question": "   "})
    assert blank_resp.status_code == 422

    # Missing session_id -> HTTP 404
    missing_sess = api_client.post(
        "/api/v1/query",
        json={"question": "Count customers", "session_id": "does-not-exist"},
    )
    assert missing_sess.status_code == 404

    # Enterprise query success
    ok_resp = api_client.post(
        "/api/v1/query",
        json={"question": "Show active MRR by region", "mode": "self_correcting"},
    )
    assert ok_resp.status_code == 200
    data = ok_resp.json()
    assert data["success"] is True
    assert data["status"] == "success"
    assert data["chart_spec"]["chart_type"] == "bar"
    assert data["insight"]["mode"] == "deterministic_fallback"
    assert "mrr" in data["matched_metrics"]

    # Guard-blocked query returns HTTP 200 with structured status="blocked"
    blocked_resp = api_client.post(
        "/api/v1/query",
        json={"question": "Please drop the customers table"},
    )
    assert blocked_resp.status_code == 200
    blocked_data = blocked_resp.json()
    assert blocked_data["success"] is False
    assert blocked_data["status"] == "blocked"
    assert blocked_data["guard_blocked"] is True
    assert blocked_data["chart_spec"] is None
    assert blocked_data["insight"] is None

    # Audit log & summary endpoints reflect both queries
    audit_resp = api_client.get("/api/v1/audit?limit=10")
    assert audit_resp.status_code == 200
    events = audit_resp.json()
    assert len(events) == 2
    assert events[0]["status"] == "blocked"
    assert events[1]["status"] == "success"

    blocked_only = api_client.get("/api/v1/audit?status=blocked")
    assert blocked_only.status_code == 200
    assert len(blocked_only.json()) == 1

    summary_resp = api_client.get("/api/v1/audit/summary")
    assert summary_resp.status_code == 200
    summary = summary_resp.json()
    assert summary["total_queries"] == 2
    assert summary["success_count"] == 1
    assert summary["blocked_count"] == 1
    assert summary["success_rate_pct"] == 50.0
    assert summary["block_rate_pct"] == 50.0


def test_upload_session_lifecycle_isolated_query_and_validation_errors(
    api_client: TestClient,
) -> None:
    # Bad extension -> 400
    bad_ext = api_client.post(
        "/api/v1/sessions/upload",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert bad_ext.status_code == 400

    # Empty file -> 400
    empty_file = api_client.post(
        "/api/v1/sessions/upload",
        files={"file": ("empty.csv", b"", "text/csv")},
    )
    assert empty_file.status_code == 400

    # Oversize (>1 MB configured in fixture) -> 413
    oversize = api_client.post(
        "/api/v1/sessions/upload",
        files={"file": ("big.csv", b"a" * (1024 * 1024 + 10), "text/csv")},
    )
    assert oversize.status_code == 413

    # Valid CSV upload
    csv_payload = b"month,revenue_usd\n2025-01,1000\n2025-02,1500\n2025-03,2100\n"
    upload_resp = api_client.post(
        "/api/v1/sessions/upload",
        files={"file": ("sales_upload.csv", csv_payload, "text/csv")},
    )
    assert upload_resp.status_code == 200
    session_info = upload_resp.json()
    session_id = session_info["session_id"]
    assert session_info["table_name"] == "sales_upload"
    assert session_info["row_count"] == 3

    # List sessions
    list_resp = api_client.get("/api/v1/sessions")
    assert list_resp.status_code == 200
    assert [s["session_id"] for s in list_resp.json()] == [session_id]

    # Schema for uploaded session returns empty semantic metrics
    schema_resp = api_client.get(f"/api/v1/schema?session_id={session_id}")
    assert schema_resp.status_code == 200
    schema_body = schema_resp.json()
    assert schema_body["source"] == "upload_session"
    assert schema_body["metrics"] == []
    assert [t["name"] for t in schema_body["schema_catalog"]["tables"]] == ["sales_upload"]

    # Query uploaded session
    query_resp = api_client.post(
        "/api/v1/query",
        json={"question": "Show monthly revenue trend", "session_id": session_id},
    )
    assert query_resp.status_code == 200
    q_body = query_resp.json()
    assert q_body["success"] is True
    assert q_body["session_id"] == session_id
    assert q_body["chart_spec"]["chart_type"] == "line"
    assert q_body["chart_spec"]["x_key"] == "month"

    # Audit log filters by session_id
    sess_audit = api_client.get(f"/api/v1/audit?session_id={session_id}")
    assert sess_audit.status_code == 200
    assert len(sess_audit.json()) == 1

    # Delete session
    del_resp = api_client.delete(f"/api/v1/sessions/{session_id}")
    assert del_resp.status_code == 200
    assert del_resp.json() == {"deleted": True, "session_id": session_id}

    # Deleting again or querying schema returns 404
    assert api_client.delete(f"/api/v1/sessions/{session_id}").status_code == 404
    assert api_client.get(f"/api/v1/schema?session_id={session_id}").status_code == 404
