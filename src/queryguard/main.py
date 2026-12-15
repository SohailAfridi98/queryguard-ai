"""FastAPI application entrypoint for QueryGuard AI."""

from fastapi import FastAPI

from queryguard.core.config import get_settings
from queryguard.core.logging import configure_logging, get_logger

logger = get_logger(__name__)


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = get_settings()
    configure_logging(settings.log_level)

    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
    )

    @application.get("/health")
    def health() -> dict[str, str]:
        current = get_settings()
        return {
            "status": "ok",
            "app": current.app_name,
            "version": current.app_version,
            "model": current.gemini_model,
        }

    logger.info("Application initialized", extra={"environment": settings.environment})
    return application


app = create_app()
