"""Unified AnalyticsService wiring pipeline, uploads, charting, insights, and audit logging."""

from __future__ import annotations

import time

from pydantic import BaseModel, Field

from queryguard.audit.audit_log import AuditEventCreate, AuditStatus, QueryAuditLog
from queryguard.config import Settings, get_settings
from queryguard.db.executor import ExecutionResult, SafeSQLExecutor
from queryguard.db.introspect import SchemaCatalog
from queryguard.db.session_manager import SessionNotFoundError, UploadSessionManager
from queryguard.llm.insight_synthesizer import InsightResult, InsightSynthesizer
from queryguard.pipeline.query_pipeline import (
    AttemptRecord,
    PipelineMode,
    PipelineResult,
    QueryPipeline,
    SQLGeneratorProtocol,
)
from queryguard.semantic.layer import SemanticLayer
from queryguard.semantic.pruner import SchemaPruner
from queryguard.viz.chart_spec import ChartSpec, build_chart_spec


class AnalyticsResponse(BaseModel):
    """Unified, API-ready response returned by AnalyticsService.ask()."""

    audit_id: int
    session_id: str | None = None
    mode: PipelineMode
    status: AuditStatus
    question: str
    success: bool
    final_sql: str | None = None
    execution_result: ExecutionResult | None = None
    chart_spec: ChartSpec | None = None
    insight: InsightResult | None = None
    error: str | None = None
    guard_blocked: bool = False
    guard_reason: str | None = None
    attempts: list[AttemptRecord] = Field(default_factory=list)
    retries_used: int = 0
    recovered_via_retry: bool = False
    selected_tables: list[str] = Field(default_factory=list)
    total_tables: int = 0
    matched_metrics: list[str] = Field(default_factory=list)
    execution_ms: float | None = None
    total_latency_ms: float = 0.0


def _classify_status(pipeline_result: PipelineResult) -> AuditStatus:
    if pipeline_result.success:
        return "success"
    if pipeline_result.guard_blocked:
        return "blocked"
    if pipeline_result.attempts and pipeline_result.attempts[-1].error_type == "QueryTimeoutError":
        return "timeout"
    return "error"


class AnalyticsService:
    """High-level analytics service orchestrating Text-to-SQL, charts, insights, and audit logs."""

    def __init__(
        self,
        *,
        generator: SQLGeneratorProtocol,
        executor: SafeSQLExecutor,
        catalog: SchemaCatalog,
        semantic_layer: SemanticLayer | None = None,
        pruner: SchemaPruner | None = None,
        session_manager: UploadSessionManager | None = None,
        insight_synthesizer: InsightSynthesizer | None = None,
        audit_log: QueryAuditLog | None = None,
        max_retries: int | None = None,
        settings: Settings | None = None,
    ) -> None:
        active_settings = settings or get_settings()
        self.settings = active_settings
        self.generator = generator
        self.executor = executor
        self.catalog = catalog
        self.semantic_layer = semantic_layer or SemanticLayer()
        self.pruner = pruner or SchemaPruner()
        self.session_manager = session_manager
        self.insight_synthesizer = insight_synthesizer or InsightSynthesizer(
            settings=active_settings
        )
        self.audit_log = audit_log or QueryAuditLog(db_path=active_settings.audit_db_path)
        self.max_retries = (
            active_settings.self_correction_max_retries
            if max_retries is None
            else int(max_retries)
        )

    def ask(
        self,
        question: str,
        mode: PipelineMode | str = PipelineMode.SELF_CORRECTING,
        session_id: str | None = None,
        include_insights: bool = True,
    ) -> AnalyticsResponse:
        """Run an analytics question end-to-end with charting, grounded insights, and audit log."""
        if not question or not question.strip():
            raise ValueError("question must be a non-empty string")

        resolved_mode = PipelineMode(mode)
        total_started = time.perf_counter()

        if session_id is not None:
            if self.session_manager is None:
                raise SessionNotFoundError("Ad-hoc upload sessions are not configured.")
            upload_session = self.session_manager.get_session(session_id)
            session_executor = upload_session.create_executor(
                guard=self.executor.guard,
                timeout_seconds=self.executor.timeout_seconds,
            )
            pipeline = QueryPipeline(
                generator=self.generator,
                executor=session_executor,
                catalog=upload_session.schema_catalog,
                semantic_layer=SemanticLayer(),
                pruner=self.pruner,
                max_retries=self.max_retries,
            )
            with upload_session.lock:
                if upload_session.closed:
                    raise SessionNotFoundError(
                        f"Upload session '{session_id}' was closed before execution."
                    )
                pipeline_result = pipeline.run(question, mode=resolved_mode)
        else:
            pipeline = QueryPipeline(
                generator=self.generator,
                executor=self.executor,
                catalog=self.catalog,
                semantic_layer=self.semantic_layer,
                pruner=self.pruner,
                max_retries=self.max_retries,
            )
            pipeline_result = pipeline.run(question, mode=resolved_mode)

        status = _classify_status(pipeline_result)
        chart_spec: ChartSpec | None = None
        insight: InsightResult | None = None

        if pipeline_result.success and pipeline_result.execution_result is not None:
            chart_spec = build_chart_spec(
                pipeline_result.execution_result,
                question=question,
            )
            if include_insights:
                insight = self.insight_synthesizer.synthesize(
                    question=question,
                    final_sql=pipeline_result.final_sql or "",
                    result=pipeline_result.execution_result,
                    matched_metrics=pipeline_result.matched_metrics,
                )

        total_latency_ms = round((time.perf_counter() - total_started) * 1000.0, 3)
        guard_reason = pipeline_result.error if pipeline_result.guard_blocked else None
        execution_ms = (
            pipeline_result.execution_result.execution_ms
            if pipeline_result.execution_result is not None
            else None
        )
        row_count = (
            pipeline_result.execution_result.row_count
            if pipeline_result.execution_result is not None
            else 0
        )

        audit_event = self.audit_log.record(
            AuditEventCreate(
                session_id=session_id,
                mode=resolved_mode.value,
                question=question,
                final_sql=pipeline_result.final_sql,
                status=status,
                guard_blocked=pipeline_result.guard_blocked,
                guard_reason=guard_reason,
                retries_used=pipeline_result.retries_used,
                row_count=row_count,
                execution_ms=execution_ms,
                total_latency_ms=total_latency_ms,
                chart_type=chart_spec.chart_type if chart_spec is not None else None,
                matched_metrics=pipeline_result.matched_metrics,
                error_message=pipeline_result.error,
            )
        )

        return AnalyticsResponse(
            audit_id=audit_event.id,
            session_id=session_id,
            mode=resolved_mode,
            status=status,
            question=question,
            success=pipeline_result.success,
            final_sql=pipeline_result.final_sql,
            execution_result=pipeline_result.execution_result,
            chart_spec=chart_spec,
            insight=insight,
            error=pipeline_result.error,
            guard_blocked=pipeline_result.guard_blocked,
            guard_reason=guard_reason,
            attempts=pipeline_result.attempts,
            retries_used=pipeline_result.retries_used,
            recovered_via_retry=pipeline_result.recovered_via_retry,
            selected_tables=pipeline_result.selected_tables,
            total_tables=pipeline_result.total_tables,
            matched_metrics=pipeline_result.matched_metrics,
            execution_ms=execution_ms,
            total_latency_ms=total_latency_ms,
        )
