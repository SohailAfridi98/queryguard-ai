"""Application configuration loaded from environment variables and .env files."""

from __future__ import annotations

from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for QueryGuard AI."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "QueryGuard AI"
    app_version: str = "0.1.0"
    environment: str = "development"
    log_level: str = "INFO"

    # Database & SQL execution guard settings
    duckdb_path: str = "data/queryguard.duckdb"
    sql_max_rows: int = 100
    sql_timeout_seconds: float = 5.0

    # Gemini LLM settings
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_max_retries: int = 3
    gemini_retry_base_delay: float = 1.0

    # Semantic layer & self-correction settings
    semantic_layer_path: str = "config/semantic_layer.yaml"
    self_correction_max_retries: int = 2

    # Audit log & ad-hoc upload session settings
    audit_db_path: str = "data/audit.sqlite"
    upload_max_file_size_mb: int = 10
    upload_max_sessions: int = 20
    upload_session_ttl_seconds: int = 1800

    # Legacy / Phase 0 compatibility settings
    max_sql_rows: int = 500
    query_timeout_seconds: int = 10
    max_repair_retries: int = 2

    @field_validator("gemini_api_key", mode="before")
    @classmethod
    def _empty_key_to_none(cls, value: str | None) -> str | None:
        if isinstance(value, str) and not value.strip():
            return None
        return value


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
