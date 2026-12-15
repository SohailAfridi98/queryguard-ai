"""Append-only SQLite query audit log with immutability triggers and SHA-256 hash chain."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, Field

AuditStatus = Literal["success", "blocked", "error", "timeout"]
GENESIS_HASH: Final[str] = "0" * 64

_TABLE_SQL: Final[str] = """
CREATE TABLE IF NOT EXISTS query_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_utc TEXT NOT NULL,
    session_id TEXT,
    mode TEXT NOT NULL,
    question TEXT NOT NULL,
    final_sql TEXT,
    status TEXT NOT NULL CHECK (status IN ('success', 'blocked', 'error', 'timeout')),
    guard_blocked INTEGER NOT NULL,
    guard_reason TEXT,
    retries_used INTEGER NOT NULL,
    row_count INTEGER NOT NULL,
    execution_ms REAL,
    total_latency_ms REAL NOT NULL,
    chart_type TEXT,
    matched_metrics_json TEXT NOT NULL,
    error_message TEXT,
    prev_hash TEXT NOT NULL,
    row_hash TEXT NOT NULL
);
"""

_TRIGGERS_SQL: Final[str] = """
CREATE TRIGGER IF NOT EXISTS trg_query_audit_log_no_update
BEFORE UPDATE ON query_audit_log
BEGIN
    SELECT RAISE(ABORT, 'query_audit_log is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_query_audit_log_no_delete
BEFORE DELETE ON query_audit_log
BEGIN
    SELECT RAISE(ABORT, 'query_audit_log is append-only');
END;
"""


class AuditEventCreate(BaseModel):
    """Input payload for appending a query execution event to the audit log."""

    timestamp_utc: str | None = None
    session_id: str | None = None
    mode: str
    question: str
    final_sql: str | None = None
    status: AuditStatus
    guard_blocked: bool = False
    guard_reason: str | None = None
    retries_used: int = 0
    row_count: int = 0
    execution_ms: float | None = None
    total_latency_ms: float = 0.0
    chart_type: str | None = None
    matched_metrics: list[str] = Field(default_factory=list)
    error_message: str | None = None


class AuditEvent(BaseModel):
    """Persisted append-only query audit event with SHA-256 chain hashes."""

    id: int
    timestamp_utc: str
    session_id: str | None = None
    mode: str
    question: str
    final_sql: str | None = None
    status: AuditStatus
    guard_blocked: bool
    guard_reason: str | None = None
    retries_used: int
    row_count: int
    execution_ms: float | None = None
    total_latency_ms: float
    chart_type: str | None = None
    matched_metrics: list[str] = Field(default_factory=list)
    error_message: str | None = None
    prev_hash: str = GENESIS_HASH
    row_hash: str = ""


class AuditChainVerification(BaseModel):
    """Result of verifying the SHA-256 hash chain over query_audit_log."""

    valid: bool
    checked_rows: int
    broken_at_id: int | None = None
    reason: str | None = None


class AuditSummary(BaseModel):
    """Aggregate audit statistics across all logged queries."""

    total_queries: int
    success_count: int
    blocked_count: int
    error_count: int
    timeout_count: int = 0
    block_rate_pct: float
    success_rate_pct: float
    avg_latency_ms: float
    chain_valid: bool = True


def _compute_row_hash(
    *,
    timestamp_utc: str,
    session_id: str | None,
    mode: str,
    question: str,
    final_sql: str | None,
    status: str,
    guard_blocked: bool,
    guard_reason: str | None,
    retries_used: int,
    row_count: int,
    execution_ms: float | None,
    total_latency_ms: float,
    chart_type: str | None,
    matched_metrics_json: str,
    error_message: str | None,
    prev_hash: str,
) -> str:
    """Compute a deterministic SHA-256 digest over canonical audit fields and prev_hash."""
    canonical_payload: dict[str, Any] = {
        "timestamp_utc": str(timestamp_utc),
        "session_id": session_id,
        "mode": str(mode),
        "question": str(question),
        "final_sql": final_sql,
        "status": str(status),
        "guard_blocked": bool(guard_blocked),
        "guard_reason": guard_reason,
        "retries_used": int(retries_used),
        "row_count": int(row_count),
        "execution_ms": float(execution_ms) if execution_ms is not None else None,
        "total_latency_ms": float(total_latency_ms),
        "chart_type": chart_type,
        "matched_metrics_json": str(matched_metrics_json),
        "error_message": error_message,
        "prev_hash": str(prev_hash),
    }
    serialized = json.dumps(
        canonical_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _row_to_event(row: sqlite3.Row) -> AuditEvent:
    raw_metrics = row["matched_metrics_json"]
    try:
        parsed_metrics = json.loads(raw_metrics) if raw_metrics else []
    except json.JSONDecodeError:
        parsed_metrics = []
    if not isinstance(parsed_metrics, list):
        parsed_metrics = []

    return AuditEvent(
        id=int(row["id"]),
        timestamp_utc=str(row["timestamp_utc"]),
        session_id=row["session_id"],
        mode=str(row["mode"]),
        question=str(row["question"]),
        final_sql=row["final_sql"],
        status=row["status"],
        guard_blocked=bool(row["guard_blocked"]),
        guard_reason=row["guard_reason"],
        retries_used=int(row["retries_used"]),
        row_count=int(row["row_count"]),
        execution_ms=float(row["execution_ms"]) if row["execution_ms"] is not None else None,
        total_latency_ms=float(row["total_latency_ms"]),
        chart_type=row["chart_type"],
        matched_metrics=[str(m) for m in parsed_metrics],
        error_message=row["error_message"],
        prev_hash=str(row["prev_hash"]),
        row_hash=str(row["row_hash"]),
    )


class QueryAuditLog:
    """Append-only, SHA-256 hash-chained SQLite audit log for QueryGuard AI."""

    def __init__(self, db_path: str | Path = "data/audit.sqlite") -> None:
        self._is_memory = str(db_path) == ":memory:"
        self.db_path: str | Path = ":memory:" if self._is_memory else Path(db_path)
        self._lock = threading.RLock()
        self._mem_conn: sqlite3.Connection | None = None

        if not self._is_memory:
            assert isinstance(self.db_path, Path)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._mem_conn.row_factory = sqlite3.Row

        self._initialize_schema()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        if self._is_memory:
            assert self._mem_conn is not None
            yield self._mem_conn
            return

        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _initialize_schema(self) -> None:
        with self._lock, self._connection() as conn:
            conn.executescript(_TABLE_SQL)
            existing_cols = {
                str(row["name"]).lower()
                for row in conn.execute("PRAGMA table_info(query_audit_log)").fetchall()
            }
            migrated = False
            if "prev_hash" not in existing_cols:
                conn.execute(
                    "ALTER TABLE query_audit_log ADD COLUMN prev_hash TEXT NOT NULL DEFAULT ''"
                )
                migrated = True
            if "row_hash" not in existing_cols:
                conn.execute(
                    "ALTER TABLE query_audit_log ADD COLUMN row_hash TEXT NOT NULL DEFAULT ''"
                )
                migrated = True

            if migrated:
                # One-time migration backfill for legacy v1.0 SQLite rows without chain hashes.
                conn.execute("DROP TRIGGER IF EXISTS trg_query_audit_log_no_update")
                legacy_rows = conn.execute(
                    "SELECT * FROM query_audit_log ORDER BY id ASC"
                ).fetchall()
                prev = GENESIS_HASH
                for row in legacy_rows:
                    digest = _compute_row_hash(
                        timestamp_utc=str(row["timestamp_utc"]),
                        session_id=row["session_id"],
                        mode=str(row["mode"]),
                        question=str(row["question"]),
                        final_sql=row["final_sql"],
                        status=str(row["status"]),
                        guard_blocked=bool(row["guard_blocked"]),
                        guard_reason=row["guard_reason"],
                        retries_used=int(row["retries_used"]),
                        row_count=int(row["row_count"]),
                        execution_ms=(
                            float(row["execution_ms"]) if row["execution_ms"] is not None else None
                        ),
                        total_latency_ms=float(row["total_latency_ms"]),
                        chart_type=row["chart_type"],
                        matched_metrics_json=str(row["matched_metrics_json"]),
                        error_message=row["error_message"],
                        prev_hash=prev,
                    )
                    conn.execute(
                        "UPDATE query_audit_log SET prev_hash = ?, row_hash = ? WHERE id = ?",
                        (prev, digest, int(row["id"])),
                    )
                    prev = digest

            conn.executescript(_TRIGGERS_SQL)
            conn.commit()

    def record(self, entry: AuditEventCreate) -> AuditEvent:
        """Append a new hash-chained query audit event and return the persisted record."""
        timestamp = entry.timestamp_utc or datetime.now(UTC).isoformat()
        matched_metrics_json = json.dumps(list(entry.matched_metrics), ensure_ascii=False)
        exec_ms = float(entry.execution_ms) if entry.execution_ms is not None else None
        total_ms = float(entry.total_latency_ms)

        with self._lock, self._connection() as conn:
            last_row = conn.execute(
                "SELECT row_hash FROM query_audit_log ORDER BY id DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last_row["row_hash"]) if last_row is not None else GENESIS_HASH
            row_hash = _compute_row_hash(
                timestamp_utc=timestamp,
                session_id=entry.session_id,
                mode=entry.mode,
                question=entry.question,
                final_sql=entry.final_sql,
                status=entry.status,
                guard_blocked=entry.guard_blocked,
                guard_reason=entry.guard_reason,
                retries_used=int(entry.retries_used),
                row_count=int(entry.row_count),
                execution_ms=exec_ms,
                total_latency_ms=total_ms,
                chart_type=entry.chart_type,
                matched_metrics_json=matched_metrics_json,
                error_message=entry.error_message,
                prev_hash=prev_hash,
            )

            cursor = conn.execute(
                """
                INSERT INTO query_audit_log (
                    timestamp_utc,
                    session_id,
                    mode,
                    question,
                    final_sql,
                    status,
                    guard_blocked,
                    guard_reason,
                    retries_used,
                    row_count,
                    execution_ms,
                    total_latency_ms,
                    chart_type,
                    matched_metrics_json,
                    error_message,
                    prev_hash,
                    row_hash
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timestamp,
                    entry.session_id,
                    entry.mode,
                    entry.question,
                    entry.final_sql,
                    entry.status,
                    1 if entry.guard_blocked else 0,
                    entry.guard_reason,
                    int(entry.retries_used),
                    int(entry.row_count),
                    exec_ms,
                    total_ms,
                    entry.chart_type,
                    matched_metrics_json,
                    entry.error_message,
                    prev_hash,
                    row_hash,
                ),
            )
            row_id = cursor.lastrowid
            conn.commit()

            fetched = conn.execute(
                "SELECT * FROM query_audit_log WHERE id = ?",
                (row_id,),
            ).fetchone()
            assert fetched is not None
            return _row_to_event(fetched)

    def verify_chain(self) -> AuditChainVerification:
        """Verify SHA-256 prev_hash linkage and row_hash integrity across every logged row."""
        with self._lock, self._connection() as conn:
            rows = conn.execute("SELECT * FROM query_audit_log ORDER BY id ASC").fetchall()

        expected_prev = GENESIS_HASH
        checked = 0
        for row in rows:
            checked += 1
            row_id = int(row["id"])
            stored_prev = str(row["prev_hash"])
            stored_hash = str(row["row_hash"])

            if stored_prev != expected_prev:
                return AuditChainVerification(
                    valid=False,
                    checked_rows=checked,
                    broken_at_id=row_id,
                    reason=(
                        f"Chain link broken at id={row_id}: prev_hash does not match "
                        "preceding row_hash."
                    ),
                )

            recomputed = _compute_row_hash(
                timestamp_utc=str(row["timestamp_utc"]),
                session_id=row["session_id"],
                mode=str(row["mode"]),
                question=str(row["question"]),
                final_sql=row["final_sql"],
                status=str(row["status"]),
                guard_blocked=bool(row["guard_blocked"]),
                guard_reason=row["guard_reason"],
                retries_used=int(row["retries_used"]),
                row_count=int(row["row_count"]),
                execution_ms=(
                    float(row["execution_ms"]) if row["execution_ms"] is not None else None
                ),
                total_latency_ms=float(row["total_latency_ms"]),
                chart_type=row["chart_type"],
                matched_metrics_json=str(row["matched_metrics_json"]),
                error_message=row["error_message"],
                prev_hash=stored_prev,
            )
            if stored_hash != recomputed:
                return AuditChainVerification(
                    valid=False,
                    checked_rows=checked,
                    broken_at_id=row_id,
                    reason=f"Payload tampered at id={row_id}: row_hash mismatch.",
                )

            expected_prev = stored_hash

        return AuditChainVerification(valid=True, checked_rows=checked)

    def list_events(
        self,
        limit: int = 50,
        status: str | None = None,
        session_id: str | None = None,
    ) -> list[AuditEvent]:
        """Return recent audit events ordered newest-first, optionally filtered."""
        if limit <= 0:
            raise ValueError("limit must be positive")

        clauses: list[str] = []
        params: list[object] = []

        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT * FROM query_audit_log {where_sql} ORDER BY id DESC LIMIT ?"
        params.append(int(limit))

        with self._lock, self._connection() as conn:
            rows = conn.execute(query, params).fetchall()
            return [_row_to_event(row) for row in rows]

    def get_summary(self) -> AuditSummary:
        """Compute aggregate counts, rates, average latency, and hash-chain validity."""
        with self._lock, self._connection() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_queries,
                    COALESCE(SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END), 0)
                        AS success_count,
                    COALESCE(SUM(CASE WHEN status = 'blocked' THEN 1 ELSE 0 END), 0)
                        AS blocked_count,
                    COALESCE(SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END), 0)
                        AS error_count,
                    COALESCE(SUM(CASE WHEN status = 'timeout' THEN 1 ELSE 0 END), 0)
                        AS timeout_count,
                    COALESCE(AVG(total_latency_ms), 0.0) AS avg_latency_ms
                FROM query_audit_log
                """
            ).fetchone()

        chain_check = self.verify_chain()

        assert row is not None
        total = int(row["total_queries"])
        success_count = int(row["success_count"])
        blocked_count = int(row["blocked_count"])
        error_count = int(row["error_count"])
        timeout_count = int(row["timeout_count"])
        avg_latency = round(float(row["avg_latency_ms"]), 3) if total > 0 else 0.0

        if total == 0:
            block_rate = 0.0
            success_rate = 0.0
        else:
            block_rate = round((blocked_count / total) * 100.0, 2)
            success_rate = round((success_count / total) * 100.0, 2)

        return AuditSummary(
            total_queries=total,
            success_count=success_count,
            blocked_count=blocked_count,
            error_count=error_count,
            timeout_count=timeout_count,
            block_rate_pct=block_rate,
            success_rate_pct=success_rate,
            avg_latency_ms=avg_latency,
            chain_valid=chain_check.valid,
        )

    def close(self) -> None:
        """Close the persistent in-memory SQLite connection if applicable."""
        with self._lock:
            if self._mem_conn is not None:
                self._mem_conn.close()
                self._mem_conn = None
