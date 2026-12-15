"""Isolated per-session in-memory DuckDB manager for ad-hoc CSV/Parquet uploads."""

from __future__ import annotations

import re
import tempfile
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import duckdb
from pydantic import BaseModel

from queryguard.db.executor import SafeSQLExecutor
from queryguard.db.introspect import ColumnInfo, SchemaCatalog, introspect_schema
from queryguard.guard.sql_guard import SQLGuard

ALLOWED_EXTENSIONS: Final[frozenset[str]] = frozenset({".csv", ".parquet"})
_SAFE_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_NON_ALNUM_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9]+")
_RESERVED_SQL_KEYWORDS: Final[frozenset[str]] = frozenset(
    {
        "all",
        "alter",
        "and",
        "as",
        "between",
        "by",
        "case",
        "create",
        "default",
        "delete",
        "distinct",
        "drop",
        "else",
        "end",
        "except",
        "exists",
        "false",
        "from",
        "group",
        "having",
        "in",
        "insert",
        "intersect",
        "into",
        "is",
        "join",
        "limit",
        "not",
        "null",
        "offset",
        "on",
        "or",
        "order",
        "select",
        "set",
        "table",
        "then",
        "true",
        "union",
        "update",
        "using",
        "values",
        "view",
        "when",
        "where",
        "with",
    }
)


class UploadValidationError(ValueError):
    """Raised when an uploaded CSV/Parquet file fails validation or ingestion."""


class SessionNotFoundError(KeyError):
    """Raised when an upload session ID does not exist or has expired."""


class UploadSessionInfo(BaseModel):
    """Public metadata for an active isolated ad-hoc upload session."""

    session_id: str
    table_name: str
    filename: str
    row_count: int
    columns: list[ColumnInfo]
    schema_catalog: SchemaCatalog
    created_at_utc: datetime
    expires_at_utc: datetime


@dataclass
class UploadSession:
    """Active isolated DuckDB session handle returned by UploadSessionManager.get_session()."""

    info: UploadSessionInfo
    conn: duckdb.DuckDBPyConnection
    lock: threading.RLock = field(default_factory=threading.RLock)
    last_accessed_utc: datetime = field(default_factory=lambda: datetime.now(UTC))
    closed: bool = False

    @property
    def session_id(self) -> str:
        return self.info.session_id

    @property
    def table_name(self) -> str:
        return self.info.table_name

    @property
    def filename(self) -> str:
        return self.info.filename

    @property
    def row_count(self) -> int:
        return self.info.row_count

    @property
    def columns(self) -> list[ColumnInfo]:
        return self.info.columns

    @property
    def schema_catalog(self) -> SchemaCatalog:
        return self.info.schema_catalog

    def create_executor(
        self,
        *,
        guard: SQLGuard | None = None,
        timeout_seconds: float = 5.0,
    ) -> SafeSQLExecutor:
        """Build a SafeSQLExecutor bound to this isolated DuckDB session."""
        return SafeSQLExecutor(
            conn=self.conn,
            guard=guard or SQLGuard(),
            timeout_seconds=timeout_seconds,
        )


def sanitize_table_name(filename: str) -> str:
    """Sanitize a filename into a safe SQL identifier matching ^[a-z][a-z0-9_]{0,62}$."""
    base = Path(filename).name
    stem = Path(base).stem.lower()
    cleaned = _NON_ALNUM_RE.sub("_", stem).strip("_")

    if not cleaned:
        cleaned = "t_uploaded_data"
    elif not cleaned[0].isalpha() or cleaned in _RESERVED_SQL_KEYWORDS:
        cleaned = f"t_{cleaned}"

    cleaned = cleaned[:63]
    if not _SAFE_IDENT_RE.match(cleaned):
        cleaned = f"t_{re.sub(r'[^a-z0-9_]', '', cleaned)}"[:63]
        if not _SAFE_IDENT_RE.match(cleaned):
            cleaned = "t_uploaded_data"
    return cleaned


def _close_quietly(conn: duckdb.DuckDBPyConnection) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _close_session_safely(session: UploadSession) -> None:
    """Acquire the session lock before closing DuckDB so in-flight queries finish cleanly."""
    with session.lock:
        if session.closed:
            return
        session.closed = True
        _close_quietly(session.conn)


class UploadSessionManager:
    """Manages isolated in-memory DuckDB sessions for ad-hoc CSV/Parquet uploads."""

    def __init__(
        self,
        *,
        max_file_size_mb: int = 10,
        max_sessions: int = 20,
        ttl_seconds: int = 1800,
        memory_limit: str = "256MB",
        threads: int = 2,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if max_file_size_mb <= 0:
            raise ValueError("max_file_size_mb must be positive")
        if max_sessions <= 0:
            raise ValueError("max_sessions must be positive")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if threads <= 0:
            raise ValueError("threads must be positive")

        self.max_file_size_mb = int(max_file_size_mb)
        self.max_file_size_bytes = self.max_file_size_mb * 1024 * 1024
        self.max_sessions = int(max_sessions)
        self.ttl_seconds = int(ttl_seconds)
        self.memory_limit = memory_limit
        self.threads = int(threads)
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._sessions: dict[str, UploadSession] = {}

    def _now(self) -> datetime:
        now = self._clock()
        return now if now.tzinfo is not None else now.replace(tzinfo=UTC)

    def _pop_expired_locked(self, now: datetime) -> list[UploadSession]:
        expired_ids = [
            sid
            for sid, sess in self._sessions.items()
            if now >= sess.info.expires_at_utc
        ]
        removed_sessions: list[UploadSession] = []
        for sid in expired_ids:
            removed = self._sessions.pop(sid, None)
            if removed is not None:
                removed_sessions.append(removed)
        return removed_sessions

    def _pop_lru_locked(self) -> list[UploadSession]:
        removed_sessions: list[UploadSession] = []
        while len(self._sessions) >= self.max_sessions:
            lru_sid = next(iter(self._sessions))
            removed = self._sessions.pop(lru_sid, None)
            if removed is not None:
                removed_sessions.append(removed)
        return removed_sessions

    def create_session(self, filename: str, content: bytes) -> UploadSessionInfo:
        """Validate and load a CSV or Parquet payload into a brand-new isolated DuckDB session."""
        if not filename or not filename.strip():
            raise UploadValidationError("Filename must be a non-empty string.")

        clean_filename = Path(filename).name
        ext = Path(clean_filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise UploadValidationError(
                f"Unsupported file extension '{ext or '(none)'}'. "
                "Only .csv and .parquet files are allowed."
            )

        if not isinstance(content, (bytes, bytearray)) or len(content) == 0:
            raise UploadValidationError("Uploaded file content must not be empty.")

        if len(content) > self.max_file_size_bytes:
            raise UploadValidationError(
                f"Uploaded file exceeds maximum allowed size of {self.max_file_size_mb} MB."
            )

        table_name = sanitize_table_name(clean_filename)
        conn = duckdb.connect(
            ":memory:",
            config={
                "memory_limit": self.memory_limit,
                "threads": self.threads,
            },
        )
        try:
            with tempfile.TemporaryDirectory(prefix="queryguard_upload_") as tmp_dir:
                tmp_file = Path(tmp_dir) / f"upload{ext}"
                tmp_file.write_bytes(bytes(content))
                escaped_path = str(tmp_file).replace("'", "''")
                reader = "read_csv_auto" if ext == ".csv" else "read_parquet"
                conn.execute(
                    f'CREATE TABLE "{table_name}" AS SELECT * FROM {reader}(\'{escaped_path}\')'
                )

            catalog = introspect_schema(conn, sample_rows=2)
            table_info = catalog.get_table(table_name)
            if table_info is None:
                raise UploadValidationError("Uploaded dataset did not produce a readable table.")

            # Lock down the session connection so subsequent queries cannot access host files/net.
            conn.execute("SET enable_external_access = false")
            conn.execute("SET lock_configuration = true")
        except UploadValidationError:
            _close_quietly(conn)
            raise
        except Exception as exc:
            _close_quietly(conn)
            raise UploadValidationError(f"Failed to parse {ext} upload: {exc}") from exc

        now = self._now()
        expires_at = now + timedelta(seconds=self.ttl_seconds)
        session_id = uuid.uuid4().hex
        info = UploadSessionInfo(
            session_id=session_id,
            table_name=table_info.name,
            filename=clean_filename,
            row_count=table_info.row_count,
            columns=table_info.columns,
            schema_catalog=catalog,
            created_at_utc=now,
            expires_at_utc=expires_at,
        )
        session = UploadSession(info=info, conn=conn, last_accessed_utc=now)

        evicted: list[UploadSession] = []
        with self._lock:
            evicted.extend(self._pop_expired_locked(now))
            evicted.extend(self._pop_lru_locked())
            self._sessions[session_id] = session

        for stale in evicted:
            _close_session_safely(stale)

        return info

    def get_session(self, session_id: str) -> UploadSession:
        """Return an active UploadSession by ID, updating LRU order and raising if absent."""
        now = self._now()
        evicted: list[UploadSession] = []
        session: UploadSession | None = None
        with self._lock:
            evicted.extend(self._pop_expired_locked(now))
            session = self._sessions.get(session_id)
            if session is not None:
                session.last_accessed_utc = now
                # Refresh LRU position by reinserting at the tail of the dict
                del self._sessions[session_id]
                self._sessions[session_id] = session

        for stale in evicted:
            _close_session_safely(stale)

        if session is None or session.closed:
            raise SessionNotFoundError(f"Upload session '{session_id}' not found or expired.")
        return session

    def delete_session(self, session_id: str) -> bool:
        """Close and delete an upload session safely. Returns True if a session was removed."""
        now = self._now()
        evicted: list[UploadSession] = []
        removed: UploadSession | None = None
        with self._lock:
            evicted.extend(self._pop_expired_locked(now))
            removed = self._sessions.pop(session_id, None)

        for stale in evicted:
            _close_session_safely(stale)

        if removed is None:
            return False
        _close_session_safely(removed)
        return True

    def list_sessions(self) -> list[UploadSessionInfo]:
        """Prune expired sessions and return metadata for all active sessions."""
        now = self._now()
        evicted: list[UploadSession] = []
        with self._lock:
            evicted.extend(self._pop_expired_locked(now))
            active = [sess.info for sess in self._sessions.values()]

        for stale in evicted:
            _close_session_safely(stale)
        return active

    def close_all(self) -> None:
        """Close all active DuckDB session connections safely and clear the registry."""
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            _close_session_safely(sess)
