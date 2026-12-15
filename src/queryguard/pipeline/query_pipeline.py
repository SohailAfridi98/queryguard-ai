"""Bounded self-correcting Text-to-SQL orchestration pipeline."""

from __future__ import annotations

import time
from enum import StrEnum
from typing import Literal, Protocol

import duckdb
from pydantic import BaseModel, Field

from queryguard.config import get_settings
from queryguard.core.logging import get_logger
from queryguard.db.executor import ExecutionResult, QueryTimeoutError, SafeSQLExecutor
from queryguard.db.introspect import SchemaCatalog
from queryguard.guard.sql_guard import SQLGuardError
from queryguard.semantic.layer import SemanticLayer
from queryguard.semantic.pruner import SchemaPruner
from queryguard.semantic.validator import SemanticValidator

logger = get_logger(__name__)


class PipelineMode(StrEnum):
    """Supported execution modes for QueryPipeline."""

    BASELINE = "baseline"
    GUARDED_SEMANTIC = "guarded_semantic"
    SELF_CORRECTING = "self_correcting"


class SQLGeneratorProtocol(Protocol):
    """Protocol satisfied by GeminiSQLGenerator and offline mock generators."""

    def generate_sql(self, question: str, schema: SchemaCatalog | str) -> str:
        """Generate an initial SQL query for the question and schema context."""
        ...

    def repair_sql(
        self,
        question: str,
        schema_context: str,
        failed_sql: str,
        error_message: str,
    ) -> str:
        """Repair a previously failed SQL query using the exact error message."""
        ...


class AttemptRecord(BaseModel):
    """Audit record for a single SQL generation/repair and execution attempt."""

    attempt: int
    sql: str
    status: Literal[
        "success",
        "guard_blocked",
        "semantic_error",
        "execution_error",
        "generation_error",
    ]
    error_type: str | None = None
    error_message: str | None = None


class PipelineResult(BaseModel):
    """Structured result returned by QueryPipeline.run()."""

    mode: PipelineMode
    question: str
    success: bool
    final_sql: str | None = None
    execution_result: ExecutionResult | None = None
    error: str | None = None
    attempts: list[AttemptRecord] = Field(default_factory=list)
    retries_used: int = 0
    recovered_via_retry: bool = False
    semantic_issues_caught: int = 0
    semantic_recovered_via_retry: bool = False
    guard_blocked: bool = False
    selected_tables: list[str] = Field(default_factory=list)
    total_tables: int = 0
    matched_metrics: list[str] = Field(default_factory=list)
    latency_ms: float = 0.0


class QueryPipeline:
    """Orchestrates schema pruning, SQL generation, guardrails, semantic checks, and repair."""

    def __init__(
        self,
        *,
        generator: SQLGeneratorProtocol,
        executor: SafeSQLExecutor,
        catalog: SchemaCatalog,
        semantic_layer: SemanticLayer | None = None,
        pruner: SchemaPruner | None = None,
        semantic_validator: SemanticValidator | None = None,
        max_retries: int | None = None,
    ) -> None:
        resolved_retries = (
            get_settings().self_correction_max_retries
            if max_retries is None
            else int(max_retries)
        )
        if resolved_retries < 0:
            raise ValueError("max_retries must be >= 0")

        self.generator = generator
        self.executor = executor
        self.catalog = catalog
        self.semantic_layer = semantic_layer or SemanticLayer()
        self.pruner = pruner or SchemaPruner()
        has_semantic_rules = bool(
            self.semantic_layer.metrics
            or self.semantic_layer.joins
            or self.semantic_layer.table_roles
        )
        self.semantic_validator: SemanticValidator | None = (
            semantic_validator
            if semantic_validator is not None
            else (SemanticValidator(self.semantic_layer) if has_semantic_rules else None)
        )
        self.max_retries = resolved_retries

    def run(
        self,
        question: str,
        mode: PipelineMode | str = PipelineMode.SELF_CORRECTING,
    ) -> PipelineResult:
        """Execute the Text-to-SQL pipeline in the requested mode."""
        if not question or not question.strip():
            raise ValueError("question must be a non-empty string")

        resolved_mode = PipelineMode(mode)
        started = time.perf_counter()
        total_tables = len(self.catalog.tables)

        if resolved_mode is PipelineMode.BASELINE:
            schema_context = self.catalog.to_prompt_text()
            selected_tables = self.catalog.table_names()
            matched_metrics: list[str] = []
            allowed_retries = 0
        else:
            pruned = self.pruner.prune(
                question,
                catalog=self.catalog,
                semantic_layer=self.semantic_layer,
            )
            schema_context = pruned.to_prompt_text()
            selected_tables = pruned.selected_table_names
            matched_metrics = pruned.matched_metric_names
            allowed_retries = (
                self.max_retries if resolved_mode is PipelineMode.SELF_CORRECTING else 0
            )

        attempts: list[AttemptRecord] = []
        last_failed_sql: str | None = None
        last_error_message: str | None = None
        last_was_guard_blocked = False
        semantic_issues_caught = 0
        saw_semantic_error = False

        use_semantic_validator = (
            resolved_mode is PipelineMode.SELF_CORRECTING
            and self.semantic_validator is not None
        )

        max_attempts = 1 + allowed_retries
        for attempt_num in range(1, max_attempts + 1):
            try:
                if attempt_num == 1:
                    candidate_sql = self.generator.generate_sql(question, schema_context)
                else:
                    assert last_failed_sql is not None
                    assert last_error_message is not None
                    candidate_sql = self.generator.repair_sql(
                        question,
                        schema_context,
                        last_failed_sql,
                        last_error_message,
                    )
            except Exception as exc:
                err_msg = str(exc)
                attempts.append(
                    AttemptRecord(
                        attempt=attempt_num,
                        sql="",
                        status="generation_error",
                        error_type=type(exc).__name__,
                        error_message=err_msg,
                    )
                )
                last_error_message = err_msg
                last_was_guard_blocked = False
                break

            # Stage 1: SQLGuard AST validation (fail-fast: never auto-repair unsafe SQL)
            guard_result = self.executor.guard.validate_and_sanitize(candidate_sql)
            if not guard_result.allowed or not guard_result.sanitized_sql:
                err_msg = guard_result.reason or "SQL query rejected by guard."
                attempts.append(
                    AttemptRecord(
                        attempt=attempt_num,
                        sql=candidate_sql,
                        status="guard_blocked",
                        error_type="guard_blocked",
                        error_message=err_msg,
                    )
                )
                last_failed_sql = candidate_sql
                last_error_message = err_msg
                last_was_guard_blocked = True
                logger.info(
                    "SQL attempt blocked by SQLGuard (fail-fast)",
                    extra={
                        "mode": resolved_mode.value,
                        "attempt": attempt_num,
                        "max_attempts": max_attempts,
                    },
                )
                break

            sanitized_sql = guard_result.sanitized_sql

            # Stage 2: Deterministic AST SemanticValidator (self_correcting + enterprise layer)
            if use_semantic_validator and self.semantic_validator is not None:
                sem_result = self.semantic_validator.validate(
                    sanitized_sql,
                    matched_metrics=matched_metrics,
                )
                if not sem_result.valid:
                    semantic_issues_caught += len(sem_result.errors)
                    saw_semantic_error = True
                    feedback = sem_result.format_repair_feedback()
                    attempts.append(
                        AttemptRecord(
                            attempt=attempt_num,
                            sql=sanitized_sql,
                            status="semantic_error",
                            error_type="semantic_error",
                            error_message=feedback,
                        )
                    )
                    last_failed_sql = sanitized_sql
                    last_error_message = feedback
                    last_was_guard_blocked = False
                    logger.info(
                        "SQL attempt failed semantic validation",
                        extra={
                            "mode": resolved_mode.value,
                            "attempt": attempt_num,
                            "max_attempts": max_attempts,
                            "issue_codes": [issue.code for issue in sem_result.errors],
                        },
                    )
                    continue

            # Stage 3: SafeSQLExecutor (re-enforces SQLGuard + DuckDB sandbox + timeout)
            try:
                exec_res = self.executor.execute(sanitized_sql)
            except SQLGuardError as exc:
                err_msg = str(exc)
                attempts.append(
                    AttemptRecord(
                        attempt=attempt_num,
                        sql=sanitized_sql,
                        status="guard_blocked",
                        error_type="guard_blocked",
                        error_message=err_msg,
                    )
                )
                last_failed_sql = sanitized_sql
                last_error_message = err_msg
                last_was_guard_blocked = True
                break
            except QueryTimeoutError as exc:
                err_msg = str(exc)
                attempts.append(
                    AttemptRecord(
                        attempt=attempt_num,
                        sql=sanitized_sql,
                        status="execution_error",
                        error_type="QueryTimeoutError",
                        error_message=err_msg,
                    )
                )
                last_failed_sql = sanitized_sql
                last_error_message = err_msg
                last_was_guard_blocked = False
                continue
            except (duckdb.Error, Exception) as exc:
                err_msg = str(exc)
                attempts.append(
                    AttemptRecord(
                        attempt=attempt_num,
                        sql=sanitized_sql,
                        status="execution_error",
                        error_type="execution_error",
                        error_message=err_msg,
                    )
                )
                last_failed_sql = sanitized_sql
                last_error_message = err_msg
                last_was_guard_blocked = False
                logger.info(
                    "SQL attempt failed execution",
                    extra={
                        "mode": resolved_mode.value,
                        "attempt": attempt_num,
                        "max_attempts": max_attempts,
                        "error_type": type(exc).__name__,
                    },
                )
                continue

            # Execution succeeded
            attempts.append(
                AttemptRecord(
                    attempt=attempt_num,
                    sql=exec_res.sanitized_sql,
                    status="success",
                )
            )
            retries_used = attempt_num - 1
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
            return PipelineResult(
                mode=resolved_mode,
                question=question,
                success=True,
                final_sql=exec_res.sanitized_sql,
                execution_result=exec_res,
                error=None,
                attempts=attempts,
                retries_used=retries_used,
                recovered_via_retry=retries_used > 0,
                semantic_issues_caught=semantic_issues_caught,
                semantic_recovered_via_retry=saw_semantic_error and retries_used > 0,
                guard_blocked=False,
                selected_tables=selected_tables,
                total_tables=total_tables,
                matched_metrics=matched_metrics,
                latency_ms=elapsed_ms,
            )

        retries_used = max(0, len(attempts) - 1)
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        return PipelineResult(
            mode=resolved_mode,
            question=question,
            success=False,
            final_sql=last_failed_sql,
            execution_result=None,
            error=last_error_message,
            attempts=attempts,
            retries_used=retries_used,
            recovered_via_retry=False,
            semantic_issues_caught=semantic_issues_caught,
            semantic_recovered_via_retry=False,
            guard_blocked=last_was_guard_blocked,
            selected_tables=selected_tables,
            total_tables=total_tables,
            matched_metrics=matched_metrics,
            latency_ms=elapsed_ms,
        )
