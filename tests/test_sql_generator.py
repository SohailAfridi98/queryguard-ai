"""Offline tests for GeminiSQLGenerator using mocked google-genai clients."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import duckdb
import pytest

from queryguard.config import Settings
from queryguard.db.introspect import introspect_schema
from queryguard.db.seed import seed_database
from queryguard.llm.sql_generator import (
    GeminiSQLGenerator,
    MissingAPIKeyError,
    SQLGenerationError,
    strip_sql_fences,
)


class _FakeModelsAPI:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def generate_content(self, *, model: str, contents: str, config: Any) -> Any:
        self.calls.append({"model": model, "contents": contents, "config": config})
        outcome = self._responses.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(text=outcome)


class _FakeGenAIClient:
    def __init__(self, responses: list[Any]) -> None:
        self.models = _FakeModelsAPI(responses)


class _RateLimitError(RuntimeError):
    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


def test_strip_sql_fences_handles_markdown_variants() -> None:
    assert strip_sql_fences("```sql\nSELECT 1;\n```") == "SELECT 1;"
    assert (
        strip_sql_fences("```duckdb\n  SELECT * FROM customers \n```")
        == "SELECT * FROM customers"
    )
    assert (
        strip_sql_fences("```\nSELECT COUNT(*) FROM orders\n```")
        == "SELECT COUNT(*) FROM orders"
    )
    assert (
        strip_sql_fences("Here is the query:\n```sql\nSELECT 42\n```\nHope this helps!")
        == "SELECT 42"
    )
    assert strip_sql_fences("   SELECT 1   ") == "SELECT 1"


def test_missing_api_key_raises_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    settings = Settings(_env_file=None, gemini_api_key=None)

    with pytest.raises(MissingAPIKeyError, match="GEMINI_API_KEY"):
        GeminiSQLGenerator(settings=settings)


def test_generate_sql_strips_fences_and_uses_default_model_and_temp() -> None:
    fake_client = _FakeGenAIClient(["```sql\nSELECT COUNT(*) FROM customers\n```"])
    settings = Settings(_env_file=None)
    generator = GeminiSQLGenerator(settings=settings, client=fake_client)

    conn = seed_database(":memory:", seed=42)
    assert isinstance(conn, duckdb.DuckDBPyConnection)
    try:
        catalog = introspect_schema(conn, sample_rows=1)
        sql = generator.generate_sql("How many customers do we have?", catalog)
    finally:
        conn.close()

    assert sql == "SELECT COUNT(*) FROM customers"
    assert len(fake_client.models.calls) == 1
    call = fake_client.models.calls[0]
    assert call["model"] == "gemini-3.5-flash-lite"
    assert call["config"].temperature == 0.0
    assert "CREATE TABLE customers" in call["contents"]


def test_generate_sql_retries_with_exponential_backoff_on_429_and_503() -> None:
    fake_client = _FakeGenAIClient(
        [
            _RateLimitError("429 RESOURCE_EXHAUSTED", code=429),
            _RateLimitError("503 Service Unavailable", code=503),
            "SELECT SUM(mrr_usd) FROM subscriptions WHERE status = 'active'",
        ]
    )
    sleeps: list[float] = []
    settings = Settings(_env_file=None, gemini_max_retries=3, gemini_retry_base_delay=1.0)
    generator = GeminiSQLGenerator(
        settings=settings,
        client=fake_client,
        sleep_fn=sleeps.append,
    )

    sql = generator.generate_sql(
        "What is total active MRR?",
        "CREATE TABLE subscriptions (mrr_usd DOUBLE);",
    )
    assert sql == "SELECT SUM(mrr_usd) FROM subscriptions WHERE status = 'active'"
    assert len(fake_client.models.calls) == 3
    assert sleeps == [1.0, 2.0]


def test_generate_sql_exhausts_retries_and_raises() -> None:
    fake_client = _FakeGenAIClient(
        [
            RuntimeError("HTTP 429 Too Many Requests"),
            RuntimeError("HTTP 429 Too Many Requests"),
            RuntimeError("HTTP 429 Too Many Requests"),
            RuntimeError("HTTP 429 Too Many Requests"),
        ]
    )
    sleeps: list[float] = []
    settings = Settings(_env_file=None, gemini_max_retries=3, gemini_retry_base_delay=0.5)
    generator = GeminiSQLGenerator(
        settings=settings,
        client=fake_client,
        sleep_fn=sleeps.append,
    )

    with pytest.raises(RuntimeError, match="429"):
        generator.generate_sql("Count orders", "CREATE TABLE orders (order_id INT);")

    assert len(fake_client.models.calls) == 4
    assert sleeps == [0.5, 1.0, 2.0]


def test_generate_sql_does_not_retry_non_retryable_errors_or_empty_output() -> None:
    fake_client = _FakeGenAIClient([ValueError("Invalid prompt payload")])
    sleeps: list[float] = []
    generator = GeminiSQLGenerator(
        settings=Settings(_env_file=None),
        client=fake_client,
        sleep_fn=sleeps.append,
    )

    with pytest.raises(ValueError, match="Invalid prompt payload"):
        generator.generate_sql("Count orders", "CREATE TABLE orders (order_id INT);")
    assert sleeps == []
    assert len(fake_client.models.calls) == 1

    empty_client = _FakeGenAIClient(["```sql\n   \n```"])
    empty_gen = GeminiSQLGenerator(settings=Settings(_env_file=None), client=empty_client)
    with pytest.raises(SQLGenerationError):
        empty_gen.generate_sql("Count orders", "CREATE TABLE orders (order_id INT);")


def test_repair_sql_strips_fences_and_retries_on_429() -> None:
    fake_client = _FakeGenAIClient(
        [
            _RateLimitError("429 RESOURCE_EXHAUSTED", code=429),
            "```sql\nSELECT SUM(mrr_usd) FROM subscriptions WHERE status = 'active'\n```",
        ]
    )
    sleeps: list[float] = []
    settings = Settings(_env_file=None, gemini_max_retries=2, gemini_retry_base_delay=0.25)
    generator = GeminiSQLGenerator(
        settings=settings,
        client=fake_client,
        sleep_fn=sleeps.append,
    )

    repaired = generator.repair_sql(
        question="What is total active MRR?",
        schema_context="CREATE TABLE subscriptions (mrr_usd DOUBLE, status VARCHAR);",
        failed_sql="SELECT SUM(mrr) FROM subscriptions",
        error_message='Binder Error: Referenced column "mrr" not found in FROM clause!',
    )

    assert repaired == "SELECT SUM(mrr_usd) FROM subscriptions WHERE status = 'active'"
    assert len(fake_client.models.calls) == 2
    assert sleeps == [0.25]
    prompt_sent = fake_client.models.calls[0]["contents"]
    assert "SELECT SUM(mrr) FROM subscriptions" in prompt_sent
    assert 'Referenced column "mrr" not found' in prompt_sent
