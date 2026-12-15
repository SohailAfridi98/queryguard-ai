"""Offline tests for configuration loading and secret-redacting logging."""

from __future__ import annotations

import json
import logging

import pytest

from queryguard.core.config import Settings, get_settings
from queryguard.core.logging import (
    REDACTED,
    JsonFormatter,
    SecretRedactingFilter,
    redact_secrets,
)


def test_settings_loads_without_gemini_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)

    settings = Settings(_env_file=None)

    assert settings.app_name == "QueryGuard AI"
    assert settings.app_version == "0.1.0"
    assert settings.environment == "development"
    assert settings.log_level == "INFO"
    assert settings.gemini_api_key is None
    assert settings.gemini_model == "gemini-3.5-flash-lite"
    assert settings.max_sql_rows == 500
    assert settings.query_timeout_seconds == 10
    assert settings.max_repair_retries == 2
    assert settings.semantic_layer_path == "config/semantic_layer.yaml"
    assert settings.self_correction_max_retries == 2
    assert settings.audit_db_path == "data/audit.sqlite"
    assert settings.upload_max_file_size_mb == 10
    assert settings.upload_max_sessions == 20
    assert settings.upload_session_ttl_seconds == 1800


def test_settings_treats_blank_gemini_api_key_as_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "   ")

    settings = Settings(_env_file=None)

    assert settings.gemini_api_key is None


def test_get_settings_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    get_settings.cache_clear()
    try:
        first = get_settings()
        second = get_settings()
        assert first is second
        assert first.gemini_model == "gemini-3.5-flash-lite"
    finally:
        get_settings.cache_clear()


def test_secret_redacting_filter_masks_aiza_key() -> None:
    secret_key = "AIzaSyD-ExampleFakeKey1234567890abcdef"
    record = logging.LogRecord(
        name="queryguard.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Upstream call failed with key %s",
        args=(secret_key,),
        exc_info=None,
    )

    log_filter = SecretRedactingFilter()
    assert log_filter.filter(record) is True

    rendered = record.getMessage()
    assert secret_key not in rendered
    assert "AIza" not in rendered
    assert REDACTED in rendered


def test_secret_redacting_filter_masks_env_and_bearer_tokens() -> None:
    raw = "GEMINI_API_KEY=super-secret-value Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.token"
    sanitized = redact_secrets(raw)

    assert "super-secret-value" not in sanitized
    assert "eyJhbGciOiJIUzI1NiJ9.token" not in sanitized
    assert sanitized.count(REDACTED) == 2


def test_json_formatter_outputs_redacted_json() -> None:
    secret_key = "AIzaSyTestKey9876543210"
    record = logging.LogRecord(
        name="queryguard.test",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg=f"Attempted request using {secret_key}",
        args=(),
        exc_info=None,
    )
    SecretRedactingFilter().filter(record)

    output = JsonFormatter().format(record)
    parsed = json.loads(output)

    assert parsed["level"] == "WARNING"
    assert parsed["logger"] == "queryguard.test"
    assert secret_key not in parsed["message"]
    assert REDACTED in parsed["message"]
    assert "timestamp" in parsed


def test_secret_redacting_filter_masks_sensitive_extra_fields() -> None:
    record = logging.LogRecord(
        name="queryguard.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Loaded configuration",
        args=(),
        exc_info=None,
    )
    record.gemini_api_key = "non-aiza-secret-value"
    record.headers = {"Authorization": "Bearer secret.jwt.token"}

    SecretRedactingFilter().filter(record)
    parsed = json.loads(JsonFormatter().format(record))

    assert parsed["gemini_api_key"] == REDACTED
    assert parsed["headers"]["Authorization"] == REDACTED
