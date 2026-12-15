"""FastAPI /api/v1/* routes for QueryGuard AI."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from pydantic import BaseModel, Field, field_validator

from queryguard.audit.audit_log import AuditEvent, AuditStatus, AuditSummary, QueryAuditLog
from queryguard.db.introspect import SchemaCatalog
from queryguard.db.session_manager import (
    SessionNotFoundError,
    UploadSessionInfo,
    UploadSessionManager,
    UploadValidationError,
)
from queryguard.guard.sql_guard import GuardResult, SQLGuard
from queryguard.pipeline.analytics_service import AnalyticsResponse, AnalyticsService
from queryguard.pipeline.query_pipeline import PipelineMode
from queryguard.semantic.layer import JoinRelationship, MetricDefinition, SemanticLayer

router = APIRouter(prefix="/api/v1", tags=["analytics"])


class QueryRequest(BaseModel):
    """Request body for POST /api/v1/query."""

    question: str
    mode: PipelineMode = PipelineMode.SELF_CORRECTING
    session_id: str | None = None
    include_insights: bool = True

    @field_validator("question")
    @classmethod
    def _validate_question(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("question must be a non-empty string")
        return cleaned


class SQLValidateRequest(BaseModel):
    """Request body for POST /api/v1/sql/validate."""

    sql: str


class SchemaResponse(BaseModel):
    """Response payload for GET /api/v1/schema."""

    source: Literal["enterprise", "upload_session"]
    session_id: str | None = None
    schema_catalog: SchemaCatalog
    metrics: list[MetricDefinition] = Field(default_factory=list)
    joins: list[JoinRelationship] = Field(default_factory=list)


class DeleteSessionResponse(BaseModel):
    """Response payload for DELETE /api/v1/sessions/{session_id}."""

    deleted: bool
    session_id: str


def get_analytics_service(request: Request) -> AnalyticsService:
    """Resolve AnalyticsService from FastAPI app.state (overridable in tests)."""
    service = getattr(request.app.state, "analytics_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AnalyticsService is not initialized.",
        )
    return service


def get_session_manager(request: Request) -> UploadSessionManager:
    """Resolve UploadSessionManager from FastAPI app.state (overridable in tests)."""
    manager = getattr(request.app.state, "session_manager", None)
    if manager is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="UploadSessionManager is not initialized.",
        )
    return manager


def get_sql_guard(request: Request) -> SQLGuard:
    """Resolve SQLGuard from FastAPI app.state (overridable in tests)."""
    guard = getattr(request.app.state, "sql_guard", None)
    if guard is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SQLGuard is not initialized.",
        )
    return guard


def get_audit_log(request: Request) -> QueryAuditLog:
    """Resolve QueryAuditLog from FastAPI app.state (overridable in tests)."""
    audit_log = getattr(request.app.state, "audit_log", None)
    if audit_log is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="QueryAuditLog is not initialized.",
        )
    return audit_log


def get_schema_catalog(request: Request) -> SchemaCatalog:
    """Resolve enterprise SchemaCatalog from FastAPI app.state (overridable in tests)."""
    catalog = getattr(request.app.state, "schema_catalog", None)
    if catalog is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SchemaCatalog is not initialized.",
        )
    return catalog


def get_semantic_layer(request: Request) -> SemanticLayer:
    """Resolve enterprise SemanticLayer from FastAPI app.state (overridable in tests)."""
    layer = getattr(request.app.state, "semantic_layer", None)
    if layer is None:
        return SemanticLayer()
    return layer


AnalyticsServiceDep = Annotated[AnalyticsService, Depends(get_analytics_service)]
SessionManagerDep = Annotated[UploadSessionManager, Depends(get_session_manager)]
SQLGuardDep = Annotated[SQLGuard, Depends(get_sql_guard)]
AuditLogDep = Annotated[QueryAuditLog, Depends(get_audit_log)]
SchemaCatalogDep = Annotated[SchemaCatalog, Depends(get_schema_catalog)]
SemanticLayerDep = Annotated[SemanticLayer, Depends(get_semantic_layer)]


@router.post("/query", response_model=AnalyticsResponse)
def run_analytics_query(
    payload: QueryRequest,
    service: AnalyticsServiceDep,
) -> AnalyticsResponse:
    """Execute a natural-language analytics question with guardrails, charting, and audit log."""
    try:
        return service.ask(
            question=payload.question,
            mode=payload.mode,
            session_id=payload.session_id,
            include_insights=payload.include_insights,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/sql/validate", response_model=GuardResult)
def validate_sql_sandbox(
    payload: SQLValidateRequest,
    guard: SQLGuardDep,
) -> GuardResult:
    """Dry-run SQLGuard AST validation and LIMIT sanitization without executing the SQL."""
    return guard.validate_and_sanitize(payload.sql)


@router.get("/schema", response_model=SchemaResponse)
def get_schema(
    catalog: SchemaCatalogDep,
    semantic_layer: SemanticLayerDep,
    session_manager: SessionManagerDep,
    session_id: Annotated[str | None, Query()] = None,
) -> SchemaResponse:
    """Return introspected schema tables and active semantic metrics for the selected dataset."""
    if session_id is not None:
        try:
            session = session_manager.get_session(session_id)
        except SessionNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        return SchemaResponse(
            source="upload_session",
            session_id=session.session_id,
            schema_catalog=session.schema_catalog,
            metrics=[],
            joins=[],
        )

    return SchemaResponse(
        source="enterprise",
        session_id=None,
        schema_catalog=catalog,
        metrics=semantic_layer.metrics,
        joins=semantic_layer.joins,
    )


@router.post("/sessions/upload", response_model=UploadSessionInfo)
async def upload_session_file(
    file: Annotated[UploadFile, File(...)],
    session_manager: SessionManagerDep,
) -> UploadSessionInfo:
    """Upload a CSV or Parquet file into an isolated in-memory DuckDB session."""
    filename = file.filename or ""
    max_bytes = session_manager.max_file_size_bytes
    chunk_size = 64 * 1024
    buffer = bytearray()

    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        buffer.extend(chunk)
        if len(buffer) > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=(
                    f"Uploaded file exceeds maximum allowed size of "
                    f"{session_manager.max_file_size_mb} MB."
                ),
            )

    content = bytes(buffer)

    try:
        return session_manager.create_session(filename=filename, content=content)
    except UploadValidationError as exc:
        msg = str(exc)
        code = (
            status.HTTP_413_CONTENT_TOO_LARGE
            if "maximum allowed size" in msg.lower()
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=msg) from exc


@router.get("/sessions", response_model=list[UploadSessionInfo])
def list_upload_sessions(
    session_manager: SessionManagerDep,
) -> list[UploadSessionInfo]:
    """List active isolated CSV/Parquet upload sessions."""
    return session_manager.list_sessions()


@router.delete("/sessions/{session_id}", response_model=DeleteSessionResponse)
def delete_upload_session(
    session_id: str,
    session_manager: SessionManagerDep,
) -> DeleteSessionResponse:
    """Close and delete an active upload session."""
    deleted = session_manager.delete_session(session_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Upload session '{session_id}' not found.",
        )
    return DeleteSessionResponse(deleted=True, session_id=session_id)


@router.get("/audit", response_model=list[AuditEvent])
def list_audit_events(
    audit_log: AuditLogDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    status_filter: Annotated[AuditStatus | None, Query(alias="status")] = None,
    session_id: Annotated[str | None, Query()] = None,
) -> list[AuditEvent]:
    """List newest-first append-only query audit events with optional filters."""
    return audit_log.list_events(
        limit=limit,
        status=status_filter,
        session_id=session_id,
    )


@router.get("/audit/summary", response_model=AuditSummary)
def get_audit_summary(
    audit_log: AuditLogDep,
) -> AuditSummary:
    """Return aggregate query audit counts, success/block rates, and average latency."""
    return audit_log.get_summary()
