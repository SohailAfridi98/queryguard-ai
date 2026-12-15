"""FastAPI application entrypoint for QueryGuard AI."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Final

import duckdb
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from queryguard.api.routes import router as api_v1_router
from queryguard.audit.audit_log import QueryAuditLog
from queryguard.core.config import Settings, get_settings
from queryguard.core.logging import configure_logging, get_logger
from queryguard.db.executor import SafeSQLExecutor
from queryguard.db.introspect import SchemaCatalog, introspect_schema
from queryguard.db.seed import seed_database
from queryguard.db.session_manager import UploadSessionManager
from queryguard.guard.sql_guard import SQLGuard
from queryguard.llm.insight_synthesizer import InsightSynthesizer
from queryguard.llm.sql_generator import GeminiSQLGenerator
from queryguard.pipeline.analytics_service import AnalyticsService
from queryguard.semantic.layer import SemanticLayer, load_semantic_layer

logger = get_logger(__name__)

_PROJECT_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
_DEFAULT_FRONTEND_DIST: Final[Path] = _PROJECT_ROOT / "frontend" / "dist"
_DEV_CORS_ORIGINS: Final[list[str]] = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
]


class _LazyGeminiSQLGenerator:
    """Defers GeminiSQLGenerator creation until first SQL call so startup works without API key."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._inner: GeminiSQLGenerator | None = None

    def _get_inner(self) -> GeminiSQLGenerator:
        if self._inner is None:
            self._inner = GeminiSQLGenerator(settings=self._settings)
        return self._inner

    def generate_sql(self, question: str, schema: SchemaCatalog | str) -> str:
        return self._get_inner().generate_sql(question, schema)

    def repair_sql(
        self,
        question: str,
        schema_context: str,
        failed_sql: str,
        error_message: str,
    ) -> str:
        return self._get_inner().repair_sql(question, schema_context, failed_sql, error_message)


def _resolve_path(raw_path: str) -> Path:
    candidate = Path(raw_path)
    if candidate.is_absolute() or candidate.exists():
        return candidate
    repo_candidate = _PROJECT_ROOT / candidate
    if repo_candidate.exists():
        return repo_candidate
    return candidate


def _mount_spa_if_present(application: FastAPI, dist_dir: Path) -> None:
    index_html = dist_dir / "index.html"
    if not index_html.is_file():
        return

    assets_dir = dist_dir / "assets"
    if assets_dir.is_dir():
        application.mount(
            "/assets",
            StaticFiles(directory=str(assets_dir)),
            name="frontend-assets",
        )

    resolved_root = dist_dir.resolve()

    @application.get("/", include_in_schema=False)
    def serve_spa_root() -> FileResponse:
        return FileResponse(index_html)

    @application.get("/{full_path:path}", include_in_schema=False)
    def serve_spa_fallback(full_path: str) -> FileResponse:
        normalized = full_path.lstrip("/")
        if (
            normalized == "api"
            or normalized.startswith("api/")
            or normalized == "health"
        ):
            raise HTTPException(status_code=404, detail="Not Found")

        candidate = (resolved_root / normalized).resolve()
        try:
            candidate.relative_to(resolved_root)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Not Found") from exc

        if candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(index_html)


def create_app(
    *,
    settings: Settings | None = None,
    initialize_state: bool = True,
    frontend_dist_dir: Path | None = None,
) -> FastAPI:
    """Create and configure the QueryGuard AI FastAPI application."""
    active_settings = settings or get_settings()
    configure_logging(active_settings.log_level)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        if initialize_state:
            current = settings or get_settings()
            db_path = Path(current.duckdb_path)
            if not db_path.exists():
                logger.info("Auto-seeding enterprise DuckDB database", extra={"path": str(db_path)})
                seed_database(db_path, overwrite=False)

            conn = duckdb.connect(str(db_path), read_only=True)
            try:
                catalog = introspect_schema(conn, sample_rows=2)
            finally:
                conn.close()

            semantic_path = _resolve_path(current.semantic_layer_path)
            if semantic_path.is_file():
                semantic_layer = load_semantic_layer(semantic_path)
            else:
                logger.warning(
                    "Semantic layer YAML not found; starting with empty SemanticLayer",
                    extra={"path": str(semantic_path)},
                )
                semantic_layer = SemanticLayer()

            sql_guard = SQLGuard(max_rows=current.sql_max_rows)
            executor = SafeSQLExecutor(
                db_path=db_path,
                guard=sql_guard,
                timeout_seconds=current.sql_timeout_seconds,
            )
            session_manager = UploadSessionManager(
                max_file_size_mb=current.upload_max_file_size_mb,
                max_sessions=current.upload_max_sessions,
                ttl_seconds=current.upload_session_ttl_seconds,
            )
            audit_log = QueryAuditLog(db_path=current.audit_db_path)
            synthesizer = InsightSynthesizer(settings=current)
            generator = _LazyGeminiSQLGenerator(settings=current)
            analytics_service = AnalyticsService(
                generator=generator,
                executor=executor,
                catalog=catalog,
                semantic_layer=semantic_layer,
                session_manager=session_manager,
                insight_synthesizer=synthesizer,
                audit_log=audit_log,
                settings=current,
            )

            application.state.schema_catalog = catalog
            application.state.semantic_layer = semantic_layer
            application.state.sql_guard = sql_guard
            application.state.session_manager = session_manager
            application.state.audit_log = audit_log
            application.state.analytics_service = analytics_service

        try:
            yield
        finally:
            if initialize_state:
                mgr = getattr(application.state, "session_manager", None)
                if mgr is not None:
                    mgr.close_all()
                log = getattr(application.state, "audit_log", None)
                if log is not None:
                    log.close()

    application = FastAPI(
        title=active_settings.app_name,
        version=active_settings.app_version,
        lifespan=lifespan,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=_DEV_CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.get("/health")
    def health() -> dict[str, str]:
        current = settings or get_settings()
        return {
            "status": "ok",
            "app": current.app_name,
            "version": current.app_version,
            "model": current.gemini_model,
        }

    application.include_router(api_v1_router)

    dist_dir = frontend_dist_dir or _DEFAULT_FRONTEND_DIST
    _mount_spa_if_present(application, dist_dir)

    logger.info("Application initialized", extra={"environment": active_settings.environment})
    return application


app = create_app()
