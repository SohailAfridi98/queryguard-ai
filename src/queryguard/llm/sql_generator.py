"""Gemini Text-to-SQL generator built on the google-genai SDK."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any, Final

from google import genai
from google.genai import types

from queryguard.config import Settings, get_settings
from queryguard.core.logging import get_logger
from queryguard.db.introspect import SchemaCatalog

logger = get_logger(__name__)

SYSTEM_PROMPT: Final[str] = (
    "You are an expert DuckDB analytics SQL generator. "
    "Given a database schema and a user question, output ONLY a single valid, read-only "
    "DuckDB SQL query (SELECT or WITH ... SELECT). "
    "Do not include explanations, comments, or markdown code fences. "
    "Use only tables and columns present in the provided schema, and match string literal "
    "values (such as status, segment, region, priority, category, and plan_tier) exactly "
    "to the sample values shown."
)

REPAIR_SYSTEM_PROMPT: Final[str] = (
    "You are an expert DuckDB analytics SQL debugger and repair assistant. "
    "Given a database schema (plus business metric definitions and canonical joins), "
    "a user question, a previous SQL query that failed, and the exact error message, "
    "output ONLY a single corrected, valid, read-only DuckDB SQL query "
    "(SELECT or WITH ... SELECT). "
    "Do not include explanations, comments, or markdown code fences. "
    "Fix the root cause indicated by the error while adhering strictly to read-only SQL "
    "and using only tables, columns, and literal values present in the provided schema."
)

_FENCED_BLOCK_RE: Final[re.Pattern[str]] = re.compile(
    r"```(?:sql|duckdb)?\s*\n?(.*?)\n?\s*```",
    re.IGNORECASE | re.DOTALL,
)

_RETRYABLE_STATUS_CODES: Final[frozenset[int]] = frozenset({429, 503})
_RETRYABLE_SUBSTRINGS: Final[tuple[str, ...]] = (
    "429",
    "503",
    "rate limit",
    "rate_limit",
    "resource_exhausted",
    "resource exhausted",
    "too many requests",
    "service unavailable",
    "temporarily unavailable",
    "unavailable",
)


class MissingAPIKeyError(RuntimeError):
    """Raised when GEMINI_API_KEY is missing and no mock/custom client was supplied."""


class SQLGenerationError(RuntimeError):
    """Raised when Gemini fails to return usable SQL."""


def strip_sql_fences(raw_text: str) -> str:
    """Extract clean SQL by stripping markdown code fences and surrounding whitespace."""
    cleaned = raw_text.strip()
    if not cleaned:
        return ""

    match = _FENCED_BLOCK_RE.search(cleaned)
    if match:
        cleaned = match.group(1).strip()

    # Strip any stray leading/trailing backticks
    cleaned = cleaned.strip("`").strip()
    return cleaned


def _is_retryable_error(exc: Exception) -> bool:
    """Return True if an exception looks like a transient 429/503/rate-limit error."""
    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and val in _RETRYABLE_STATUS_CODES:
            return True

    combined = f"{type(exc).__name__} {exc}".lower()
    return any(token in combined for token in _RETRYABLE_SUBSTRINGS)


def build_sql_prompt(question: str, schema_text: str) -> str:
    """Build a compact prompt pairing the DuckDB schema catalog with the analytics question."""
    return (
        "### DuckDB Schema\n"
        f"{schema_text}\n\n"
        "### Question\n"
        f"{question.strip()}\n\n"
        "### DuckDB SQL Query\n"
    )


def build_repair_prompt(
    question: str,
    schema_context: str,
    failed_sql: str,
    error_message: str,
) -> str:
    """Build a focused SQL repair prompt including schema context, failed SQL, and exact error."""
    return (
        "### DuckDB Schema & Business Context\n"
        f"{schema_context}\n\n"
        "### Question\n"
        f"{question.strip()}\n\n"
        "### Previous Failed SQL\n"
        f"{failed_sql.strip()}\n\n"
        "### Exact Error Message\n"
        f"{error_message.strip()}\n\n"
        "### Corrected Read-Only DuckDB SQL Query\n"
    )


class GeminiSQLGenerator:
    """Generates DuckDB SQL from natural language using Google Gemini."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        api_key: str | None = None,
        model: str | None = None,
        temperature: float = 0.0,
        max_retries: int | None = None,
        retry_base_delay: float | None = None,
        client: Any | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        active_settings = settings or get_settings()

        self.model = model or active_settings.gemini_model
        self.temperature = float(temperature)
        self.max_retries = (
            active_settings.gemini_max_retries if max_retries is None else int(max_retries)
        )
        self.retry_base_delay = (
            active_settings.gemini_retry_base_delay
            if retry_base_delay is None
            else float(retry_base_delay)
        )
        self._sleep_fn = sleep_fn

        if self.max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if self.retry_base_delay < 0:
            raise ValueError("retry_base_delay must be >= 0")

        if client is not None:
            self._client = client
        else:
            resolved_key = api_key if api_key is not None else active_settings.gemini_api_key
            if not resolved_key or not resolved_key.strip():
                raise MissingAPIKeyError(
                    "GEMINI_API_KEY is required to call Gemini. "
                    "Set GEMINI_API_KEY in your environment or .env file."
                )
            self._client = genai.Client(api_key=resolved_key.strip())

    def generate_sql(self, question: str, schema: SchemaCatalog | str) -> str:
        """Generate a read-only DuckDB SQL query for the given question and schema."""
        if not question or not question.strip():
            raise ValueError("question must be a non-empty string")

        schema_text = schema.to_prompt_text() if isinstance(schema, SchemaCatalog) else schema
        prompt = build_sql_prompt(question, schema_text)
        return self._call_model(prompt=prompt, system_instruction=SYSTEM_PROMPT)

    def repair_sql(
        self,
        question: str,
        schema_context: SchemaCatalog | str,
        failed_sql: str,
        error_message: str,
    ) -> str:
        """Repair a failed SQL query using schema context and the exact execution/guard error."""
        if not question or not question.strip():
            raise ValueError("question must be a non-empty string")
        if not failed_sql or not failed_sql.strip():
            raise ValueError("failed_sql must be a non-empty string")
        if not error_message or not error_message.strip():
            raise ValueError("error_message must be a non-empty string")

        context_text = (
            schema_context.to_prompt_text()
            if isinstance(schema_context, SchemaCatalog)
            else schema_context
        )
        prompt = build_repair_prompt(
            question=question,
            schema_context=context_text,
            failed_sql=failed_sql,
            error_message=error_message,
        )
        return self._call_model(prompt=prompt, system_instruction=REPAIR_SYSTEM_PROMPT)

    def _call_model(self, *, prompt: str, system_instruction: str) -> str:
        """Call Gemini with exponential backoff on 429/503 and strip SQL markdown fences."""
        config = types.GenerateContentConfig(
            temperature=self.temperature,
            system_instruction=system_instruction,
        )

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self._client.models.generate_content(
                    model=self.model,
                    contents=prompt,
                    config=config,
                )
                raw_text = getattr(response, "text", None) or ""
                sql = strip_sql_fences(raw_text)
                if not sql:
                    raise SQLGenerationError("Gemini returned an empty SQL response.")
                return sql
            except Exception as exc:
                if attempt < self.max_retries and _is_retryable_error(exc):
                    last_error = exc
                    delay = self.retry_base_delay * (2**attempt)
                    logger.warning(
                        "Retryable Gemini error; backing off",
                        extra={
                            "attempt": attempt + 1,
                            "max_retries": self.max_retries,
                            "delay_seconds": delay,
                            "model": self.model,
                        },
                    )
                    self._sleep_fn(delay)
                    continue
                raise

        assert last_error is not None
        raise last_error
