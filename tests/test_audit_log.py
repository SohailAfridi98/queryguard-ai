"""Offline tests for append-only SQLite QueryAuditLog."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from queryguard.audit.audit_log import GENESIS_HASH, AuditEventCreate, QueryAuditLog


def test_audit_log_records_filters_and_summarizes(tmp_path: Path) -> None:
    db_file = tmp_path / "nested" / "audit.sqlite"
    audit = QueryAuditLog(db_path=db_file)
    assert db_file.exists()

    e1 = audit.record(
        AuditEventCreate(
            mode="self_correcting",
            question="What is total active MRR?",
            final_sql="SELECT SUM(mrr_usd) FROM subscriptions WHERE status = 'active' LIMIT 100",
            status="success",
            guard_blocked=False,
            retries_used=0,
            row_count=1,
            execution_ms=1.5,
            total_latency_ms=12.0,
            chart_type="kpi",
            matched_metrics=["mrr"],
        )
    )
    e2 = audit.record(
        AuditEventCreate(
            session_id="sess-123",
            mode="self_correcting",
            question="Drop customers table",
            final_sql="DROP TABLE customers",
            status="blocked",
            guard_blocked=True,
            guard_reason="Query blocked by read-only SQL guard: blocked_ast_node:Drop",
            retries_used=2,
            row_count=0,
            execution_ms=None,
            total_latency_ms=8.0,
            chart_type=None,
            matched_metrics=[],
            error_message="Query blocked by read-only SQL guard: blocked_ast_node:Drop",
        )
    )
    e3 = audit.record(
        AuditEventCreate(
            session_id="sess-123",
            mode="guarded_semantic",
            question="Select missing column",
            final_sql="SELECT bad_col FROM sales",
            status="error",
            guard_blocked=False,
            retries_used=0,
            row_count=0,
            execution_ms=None,
            total_latency_ms=10.0,
            error_message='Binder Error: Referenced column "bad_col" not found',
        )
    )

    # Newest-first ordering
    all_events = audit.list_events(limit=10)
    assert [e.id for e in all_events] == [e3.id, e2.id, e1.id]
    assert all_events[2].matched_metrics == ["mrr"]
    assert all_events[1].guard_blocked is True

    # Filtering by status and session_id
    blocked_only = audit.list_events(status="blocked")
    assert [e.id for e in blocked_only] == [e2.id]

    session_only = audit.list_events(session_id="sess-123")
    assert [e.id for e in session_only] == [e3.id, e2.id]

    combined = audit.list_events(status="error", session_id="sess-123")
    assert [e.id for e in combined] == [e3.id]

    # Summary statistics
    summary = audit.get_summary()
    assert summary.total_queries == 3
    assert summary.success_count == 1
    assert summary.blocked_count == 1
    assert summary.error_count == 1
    assert summary.timeout_count == 0
    assert summary.success_rate_pct == pytest.approx(33.33, abs=0.01)
    assert summary.block_rate_pct == pytest.approx(33.33, abs=0.01)
    assert summary.avg_latency_ms == pytest.approx(10.0, abs=0.01)
    assert summary.chain_valid is True

    # SHA-256 chain linkage across persisted records
    assert e1.prev_hash == GENESIS_HASH
    assert len(e1.row_hash) == 64
    assert e2.prev_hash == e1.row_hash
    assert e3.prev_hash == e2.row_hash
    chain_check = audit.verify_chain()
    assert chain_check.valid is True
    assert chain_check.checked_rows == 3
    assert chain_check.broken_at_id is None


def test_audit_log_append_only_triggers_block_raw_update_and_delete(tmp_path: Path) -> None:
    db_file = tmp_path / "immutable_audit.sqlite"
    audit = QueryAuditLog(db_path=db_file)
    event = audit.record(
        AuditEventCreate(
            mode="self_correcting",
            question="Count customers",
            final_sql="SELECT COUNT(*) FROM customers LIMIT 100",
            status="success",
            row_count=1,
            total_latency_ms=5.0,
        )
    )

    conn = sqlite3.connect(str(db_file))
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(
                "UPDATE query_audit_log SET status = 'blocked' WHERE id = ?",
                (event.id,),
            )

        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(
                "DELETE FROM query_audit_log WHERE id = ?",
                (event.id,),
            )
    finally:
        conn.close()

    # Row remains untouched
    events = audit.list_events()
    assert len(events) == 1
    assert events[0].status == "success"
    assert audit.verify_chain().valid is True


def test_audit_log_hash_chain_detects_out_of_band_tampering(tmp_path: Path) -> None:
    db_file = tmp_path / "tamper_audit.sqlite"
    audit = QueryAuditLog(db_path=db_file)
    e1 = audit.record(
        AuditEventCreate(
            mode="self_correcting",
            question="Count customers",
            final_sql="SELECT COUNT(*) FROM customers LIMIT 100",
            status="success",
            row_count=1,
            total_latency_ms=4.0,
        )
    )
    e2 = audit.record(
        AuditEventCreate(
            mode="self_correcting",
            question="Drop table",
            final_sql="DROP TABLE customers",
            status="blocked",
            guard_blocked=True,
            total_latency_ms=2.0,
        )
    )
    assert audit.verify_chain().valid is True
    assert audit.get_summary().chain_valid is True

    # Simulate a privileged attacker dropping triggers and modifying row 1 out of band
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("DROP TRIGGER trg_query_audit_log_no_update")
        conn.execute(
            "UPDATE query_audit_log SET question = 'Tampered question' WHERE id = ?",
            (e1.id,),
        )
        conn.commit()
    finally:
        conn.close()

    verification = audit.verify_chain()
    assert verification.valid is False
    assert verification.broken_at_id == e1.id
    assert verification.reason is not None
    assert audit.get_summary().chain_valid is False
    assert e2.prev_hash == e1.row_hash


def test_audit_log_supports_in_memory_database() -> None:
    audit = QueryAuditLog(db_path=":memory:")
    try:
        empty_summary = audit.get_summary()
        assert empty_summary.total_queries == 0
        assert empty_summary.success_rate_pct == 0.0
        assert empty_summary.avg_latency_ms == 0.0

        audit.record(
            AuditEventCreate(
                mode="baseline",
                question="Count orders",
                status="timeout",
                total_latency_ms=5000.0,
                error_message="Query exceeded timeout of 5.00s",
            )
        )
        summary = audit.get_summary()
        assert summary.total_queries == 1
        assert summary.timeout_count == 1
        assert len(audit.list_events()) == 1
    finally:
        audit.close()
