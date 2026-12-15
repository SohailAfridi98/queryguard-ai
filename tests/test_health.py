"""Offline tests for the FastAPI /health endpoint."""

from fastapi.testclient import TestClient

from queryguard import __version__
from queryguard.core.config import get_settings
from queryguard.main import app


def test_health_returns_ok_payload() -> None:
    get_settings.cache_clear()
    settings = get_settings()

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "app": settings.app_name,
        "version": settings.app_version,
        "model": settings.gemini_model,
    }
    assert settings.app_version == __version__
