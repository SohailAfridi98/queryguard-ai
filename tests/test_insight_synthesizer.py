"""Offline tests for Grounded InsightSynthesizer (mocked Gemini + deterministic fallback)."""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from queryguard.config import Settings
from queryguard.db.executor import ExecutionResult
from queryguard.llm.insight_synthesizer import InsightSynthesizer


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


def _sample_multi_row_result() -> ExecutionResult:
    return ExecutionResult(
        columns=["region", "total_mrr"],
        rows=[
            ["NA", Decimal("62000.50")],
            ["EMEA", Decimal("45000.00")],
            ["APAC", Decimal("31000.25")],
        ],
        row_count=3,
        execution_ms=2.1,
        sanitized_sql="SELECT region, SUM(mrr_usd) AS total_mrr FROM ... LIMIT 100",
    )


def test_synthesize_uses_mocked_gemini_and_bounds_rows_to_25() -> None:
    llm_payload = json.dumps(
        {
            "summary": (
                "NA leads active MRR at 62000.5, followed by EMEA at 45000.0 and APAC at 31000.25."
            ),
            "highlights": [
                "NA is highest with 62000.5.",
                "APAC is lowest with 31000.25.",
                "3 regions are included in the result.",
                "Extra 4th bullet should be trimmed.",
            ],
        }
    )
    fake_client = _FakeGenAIClient([f"```json\n{llm_payload}\n```"])
    synth = InsightSynthesizer(settings=Settings(_env_file=None), client=fake_client)

    # Create 40 rows to verify prompt payload slices to 25 rows
    many_rows = ExecutionResult(
        columns=["region", "total_mrr"],
        rows=[[f"Region-{i}", float(i * 100)] for i in range(1, 41)],
        row_count=40,
        execution_ms=3.5,
        sanitized_sql="SELECT region, total_mrr FROM t LIMIT 100",
    )
    insight = synth.synthesize(
        question="Show MRR by region",
        final_sql=many_rows.sanitized_sql,
        result=many_rows,
        matched_metrics=["mrr"],
    )

    assert insight.mode == "llm"
    assert insight.row_count_referenced == 25
    assert len(insight.highlights) == 3
    assert "NA leads active MRR" in insight.summary
    assert len(fake_client.models.calls) == 1
    sent_contents = fake_client.models.calls[0]["contents"]
    assert '"total_row_count": 40' in sent_contents
    assert '"shown_row_count": 25' in sent_contents
    assert "Region-25" in sent_contents
    assert "Region-26" not in sent_contents


def test_synthesize_retries_on_429_and_503_with_exponential_backoff() -> None:
    fake_client = _FakeGenAIClient(
        [
            _RateLimitError("429 RESOURCE_EXHAUSTED", code=429),
            _RateLimitError("503 Service Unavailable", code=503),
            json.dumps(
                {
                    "summary": "NA generated 62000.5 in MRR across 3 regions.",
                    "highlights": ["NA leads at 62000.5."],
                }
            ),
        ]
    )
    sleeps: list[float] = []
    settings = Settings(_env_file=None, gemini_max_retries=3, gemini_retry_base_delay=0.5)
    synth = InsightSynthesizer(
        settings=settings,
        client=fake_client,
        sleep_fn=sleeps.append,
    )

    result = _sample_multi_row_result()
    insight = synth.synthesize("MRR by region", result.sanitized_sql, result)

    assert insight.mode == "llm"
    assert insight.row_count_referenced == 3
    assert len(fake_client.models.calls) == 3
    assert sleeps == [0.5, 1.0]


def test_synthesize_falls_back_deterministically_when_api_key_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    settings = Settings(_env_file=None, gemini_api_key=None)
    synth = InsightSynthesizer(settings=settings)

    result = _sample_multi_row_result()
    insight = synth.synthesize(
        "MRR by region",
        result.sanitized_sql,
        result,
        matched_metrics=["mrr"],
    )

    assert insight.mode == "deterministic_fallback"
    assert insight.row_count_referenced == 3
    assert "62,000.50" in insight.summary
    assert "31,000.25" in insight.summary
    assert "NA" in insight.summary
    assert "APAC" in insight.summary
    assert 1 <= len(insight.highlights) <= 3


def test_synthesize_falls_back_deterministically_when_llm_fails_or_returns_invalid_json() -> None:
    failing_client = _FakeGenAIClient([RuntimeError("Unexpected network failure")])
    synth = InsightSynthesizer(settings=Settings(_env_file=None), client=failing_client)

    result = _sample_multi_row_result()
    insight = synth.synthesize("MRR by region", result.sanitized_sql, result)
    assert insight.mode == "deterministic_fallback"
    assert insight.row_count_referenced == 3

    bad_json_client = _FakeGenAIClient(["not valid json at all"])
    synth_bad = InsightSynthesizer(settings=Settings(_env_file=None), client=bad_json_client)
    insight_bad = synth_bad.synthesize("MRR by region", result.sanitized_sql, result)
    assert insight_bad.mode == "deterministic_fallback"
    assert insight_bad.row_count_referenced == 3


def test_synthesize_offline_handles_empty_and_single_row_kpi() -> None:
    synth = InsightSynthesizer(settings=Settings(_env_file=None, gemini_api_key=None))

    empty = ExecutionResult(
        columns=["region", "total_mrr"],
        rows=[],
        row_count=0,
        execution_ms=0.5,
        sanitized_sql="SELECT region, total_mrr FROM t WHERE 1 = 0 LIMIT 100",
    )
    empty_insight = synth.synthesize_offline("MRR by region", empty)
    assert empty_insight.mode == "deterministic_fallback"
    assert empty_insight.row_count_referenced == 0
    assert "0 matching rows" in empty_insight.summary

    kpi = ExecutionResult(
        columns=["total_active_mrr"],
        rows=[[Decimal("138000.75")]],
        row_count=1,
        execution_ms=0.8,
        sanitized_sql="SELECT SUM(mrr_usd) AS total_active_mrr FROM subscriptions LIMIT 100",
    )
    kpi_insight = synth.synthesize_offline(
        "What is total active MRR?",
        kpi,
        matched_metrics=["mrr"],
    )
    assert kpi_insight.mode == "deterministic_fallback"
    assert kpi_insight.row_count_referenced == 1
    assert "138,000.75" in kpi_insight.summary
    assert kpi_insight.highlights == ["total_active_mrr: 138,000.75"]
