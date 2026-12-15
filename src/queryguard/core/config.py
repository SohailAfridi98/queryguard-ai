"""Application configuration loaded from environment variables and .env files."""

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
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.5-flash-lite"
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
