"""Structured JSON logging with secret redaction."""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import UTC, datetime
from typing import Any

REDACTED = "[REDACTED]"

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Google / Gemini API keys (e.g. AIzaSy...)
    (re.compile(r"AIza[0-9A-Za-z_\-]+"), REDACTED),
    # Bearer tokens in headers or logs
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-~+/]+=*"), rf"\1{REDACTED}"),
    # Explicit GEMINI_API_KEY assignments (env, JSON, key=value)
    (
        re.compile(r"""(?i)(["']?GEMINI_API_KEY["']?\s*[:=]\s*["']?)([^"'\s,;}\]]+)"""),
        rf"\1{REDACTED}",
    ),
)

_STANDARD_LOG_RECORD_ATTRS: frozenset[str] = frozenset(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()
) | {"message", "asctime"}


_SENSITIVE_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "gemini_api_key",
        "api_key",
        "authorization",
        "access_token",
        "refresh_token",
    }
)


def redact_secrets(value: str) -> str:
    """Mask known API key and bearer token patterns in a string."""
    redacted = value
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def _redact_obj(value: Any, *, key_name: str | None = None) -> Any:
    if key_name and key_name.lower() in _SENSITIVE_FIELD_NAMES and value:
        return REDACTED
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {k: _redact_obj(v, key_name=str(k)) for k, v in value.items()}
    if isinstance(value, tuple):
        return tuple(_redact_obj(item) for item in value)
    if isinstance(value, list):
        return [_redact_obj(item) for item in value]
    return value


class SecretRedactingFilter(logging.Filter):
    """Logging filter that redacts API keys and bearer tokens from log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        elif record.msg is not None:
            record.msg = redact_secrets(str(record.msg))
        if record.args:
            record.args = _redact_obj(record.args)
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text)
        for key, value in list(record.__dict__.items()):
            if key not in _STANDARD_LOG_RECORD_ATTRS:
                record.__dict__[key] = _redact_obj(value, key_name=key)
        return True


class JsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_secrets(record.getMessage()),
        }

        if record.exc_info:
            payload["exception"] = redact_secrets(self.formatException(record.exc_info))
        elif record.exc_text:
            payload["exception"] = redact_secrets(record.exc_text)

        for key, value in record.__dict__.items():
            if key not in _STANDARD_LOG_RECORD_ATTRS and key not in payload:
                payload[key] = _redact_obj(value, key_name=key)

        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Configure the root logger to emit secret-redacted JSON logs to stdout."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(SecretRedactingFilter())

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(numeric_level)
    root_logger.addHandler(handler)


def get_logger(name: str) -> logging.Logger:
    """Return a named logger."""
    return logging.getLogger(name)
