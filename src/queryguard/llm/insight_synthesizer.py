"""Grounded analytics insight synthesizer with Gemini LLM and deterministic fallback."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any, Final, Literal

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from queryguard.config import Settings, get_settings
from queryguard.core.logging import get_logger
from queryguard.db.executor import ExecutionResult
from queryguard.llm.sql_generator import _is_retryable_error
from queryguard.viz.chart_spec import to_json_safe

logger = get_logger(__name__)

INSIGHT_SYSTEM_PROMPT: Final[str] = (
    "You are a factual analytics narrator for QueryGuard AI. "
    "You will receive a user question, the executed read-only SQL query, and a bounded JSON "
    "slice of the exact executed rows. "
    "Respond ONLY with a valid JSON object matching this exact schema: "
    '{"summary": "<1 to 3 factual sentences>", '
    '"highlights": ["<bullet 1>", "<bullet 2>", "<bullet 3>"]}. '
    "STRICT GROUNDING RULES: "
    "1. Cite ONLY numbers, entity names, dates, and facts explicitly present in the provided rows "
    "or directly counted from them. "
    "2. NEVER fabricate, extrapolate, estimate, or assume figures not present in the rows. "
    "3. Keep 'summary' concise (1-3 sentences) and provide at most 3 factual strings in "
    "'highlights'. "
    "4. If shown_row_count < total_row_count, make clear that specifics refer to the shown rows. "
    "5. Do not include markdown fences or any text outside the JSON object."
)

_JSON_FENCE_RE: Final[re.Pattern[str]] = re.compile(
    r"```(?:json)?\s*\n?(.*?)\n?\s*```",
    re.IGNORECASE | re.DOTALL,
)
_NON_ADDITIVE_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "avg",
        "average",
        "csat",
        "margin",
        "mean",
        "median",
        "pct",
        "percent",
        "percentage",
        "price",
        "rate",
        "ratio",
        "score",
        "share",
    }
)


class InsightResult(BaseModel):
    """Grounded insight summary and highlights generated from executed SQL rows."""

    summary: str
    highlights: list[str] = Field(default_factory=list)
    mode: Literal["llm", "deterministic_fallback"]
    row_count_referenced: int


def _is_numeric(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, (int, float, Decimal))


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        num = float(value)
        return None if (math.isnan(num) or math.isinf(num)) else num
    return None


def _format_value(value: Any) -> str:
    if value is None:
        return "N/A"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, (float, Decimal)):
        num = float(value)
        if math.isnan(num) or math.isinf(num):
            return "N/A"
        if num == 0:
            return "0"
        if abs(num) < 0.01:
            return f"{num:.4g}"
        if num.is_integer():
            return f"{int(num):,}"
        return f"{num:,.2f}"
    safe = to_json_safe(value)
    return "N/A" if safe is None else str(safe)


def _is_non_additive_column(col_name: str) -> bool:
    tokens = set(re.findall(r"[a-z0-9]+", col_name.lower()))
    return bool(tokens & _NON_ADDITIVE_TOKENS)


def _extract_json_payload(raw_text: str) -> dict[str, Any]:
    cleaned = raw_text.strip()
    if not cleaned:
        raise ValueError("Empty LLM insight response.")

    match = _JSON_FENCE_RE.search(cleaned)
    if match:
        cleaned = match.group(1).strip()

    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object from insight synthesizer.")
    return parsed


def build_insight_prompt(
    *,
    question: str,
    final_sql: str,
    result: ExecutionResult,
    max_rows: int = 25,
    matched_metrics: list[str] | None = None,
) -> tuple[str, int]:
    """Build a bounded JSON grounding prompt from executed rows.

    Returns ``(prompt_text, shown_row_count)``.
    """
    columns = list(result.columns)
    bounded_rows = result.rows[:max_rows]
    row_dicts = [
        {
            columns[i]: to_json_safe(row[i]) if i < len(row) else None
            for i in range(len(columns))
        }
        for row in bounded_rows
    ]
    payload = {
        "question": question.strip(),
        "final_sql": final_sql.strip(),
        "matched_metrics": list(matched_metrics or []),
        "columns": columns,
        "total_row_count": result.row_count,
        "shown_row_count": len(row_dicts),
        "rows": row_dicts,
    }
    prompt = (
        "Generate a strictly grounded summary and up to 3 highlights from this query result:\n"
        f"{json.dumps(payload, ensure_ascii=False)}"
    )
    return prompt, len(row_dicts)


class InsightSynthesizer:
    """Produces grounded analytics insights via Gemini with deterministic offline fallback."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        api_key: str | None = None,
        model: str | None = None,
        temperature: float = 0.1,
        max_retries: int | None = None,
        retry_base_delay: float | None = None,
        max_rows_for_prompt: int = 25,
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
        self.max_rows_for_prompt = int(max_rows_for_prompt)
        self._sleep_fn = sleep_fn

        if self.max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if self.retry_base_delay < 0:
            raise ValueError("retry_base_delay must be >= 0")
        if self.max_rows_for_prompt <= 0:
            raise ValueError("max_rows_for_prompt must be > 0")

        if client is not None:
            self._client: Any | None = client
        else:
            resolved_key = api_key if api_key is not None else active_settings.gemini_api_key
            if resolved_key and resolved_key.strip():
                self._client = genai.Client(api_key=resolved_key.strip())
            else:
                self._client = None

    def synthesize_offline(
        self,
        question: str,
        result: ExecutionResult,
        matched_metrics: list[str] | None = None,
    ) -> InsightResult:
        """Deterministically build a factual summary and highlights directly from executed rows."""
        del question  # Summary is strictly grounded in executed rows and matched metrics.
        columns = list(result.columns)
        rows = list(result.rows)
        row_count = len(rows) if rows else result.row_count
        metrics = [m for m in (matched_metrics or []) if m]
        metric_clause = f" for {', '.join(metrics)}" if metrics else ""

        # Case 1: Empty result set
        if row_count == 0 or not columns or not rows:
            return InsightResult(
                summary=f"The query returned 0 matching rows{metric_clause}.",
                highlights=["No records matched the applied filters."],
                mode="deterministic_fallback",
                row_count_referenced=0,
            )

        # Case 2: Single-row result (KPI or single entity)
        if row_count == 1:
            row = rows[0]
            pairs = [
                (columns[i], _format_value(row[i] if i < len(row) else None))
                for i in range(len(columns))
            ]
            shown_pairs = pairs[:4]
            formatted_summary = ", ".join(f"{col} = {val}" for col, val in shown_pairs)
            summary = (
                f"The query returned 1 row{metric_clause}: {formatted_summary}."
            )
            highlights = [f"{col}: {val}" for col, val in pairs[:3]]
            return InsightResult(
                summary=summary,
                highlights=highlights,
                mode="deterministic_fallback",
                row_count_referenced=1,
            )

        # Case 3: Multi-row result
        numeric_col_indices: list[int] = []
        label_col_idx: int | None = None

        for col_idx in range(len(columns)):
            non_null = [
                row[col_idx]
                for row in rows
                if col_idx < len(row) and row[col_idx] is not None
            ]
            if not non_null:
                continue
            if all(_is_numeric(v) for v in non_null):
                numeric_col_indices.append(col_idx)
            elif label_col_idx is None:
                label_col_idx = col_idx

        if not numeric_col_indices:
            first_col = columns[0]
            sample_vals: list[str] = []
            for row in rows:
                val = _format_value(row[0] if row else None)
                if val not in sample_vals:
                    sample_vals.append(val)
                if len(sample_vals) >= 3:
                    break
            summary = (
                f"The query returned {row_count} rows{metric_clause} across "
                f"{len(columns)} column(s)."
            )
            highlights = [
                f"Total rows returned: {row_count:,}.",
                f"Sample {first_col} values: {', '.join(sample_vals)}.",
            ]
            return InsightResult(
                summary=summary,
                highlights=highlights[:3],
                mode="deterministic_fallback",
                row_count_referenced=row_count,
            )

        primary_num_idx = numeric_col_indices[0]
        primary_col_name = columns[primary_num_idx]

        scored_rows: list[tuple[int, float]] = []
        for row_idx, row in enumerate(rows):
            if primary_num_idx < len(row):
                num = _as_float(row[primary_num_idx])
                if num is not None:
                    scored_rows.append((row_idx, num))

        if not scored_rows:
            return InsightResult(
                summary=(
                    f"The query returned {row_count} rows{metric_clause}, "
                    f"with no non-null numeric values in {primary_col_name}."
                ),
                highlights=[f"Total rows returned: {row_count:,}."],
                mode="deterministic_fallback",
                row_count_referenced=row_count,
            )

        max_idx, max_val = max(scored_rows, key=lambda item: item[1])
        min_idx, min_val = min(scored_rows, key=lambda item: item[1])
        total_val = sum(val for _, val in scored_rows)
        avg_val = total_val / len(scored_rows)

        def _row_label(idx: int) -> str:
            if label_col_idx is not None and label_col_idx < len(rows[idx]):
                return f"{_format_value(rows[idx][label_col_idx])}"
            return f"row {idx + 1}"

        max_label = _row_label(max_idx)
        min_label = _row_label(min_idx)
        max_fmt = _format_value(rows[max_idx][primary_num_idx])
        min_fmt = _format_value(rows[min_idx][primary_num_idx])

        is_non_additive = _is_non_additive_column(primary_col_name)
        if is_non_additive:
            agg_sentence = (
                f"Across the {len(scored_rows):,} non-null rows, average {primary_col_name} "
                f"is {_format_value(avg_val)}."
            )
            agg_highlight = (
                f"Average {primary_col_name} across returned rows: {_format_value(avg_val)}."
            )
        else:
            agg_sentence = (
                f"Across the {len(scored_rows):,} returned rows, total {primary_col_name} "
                f"is {_format_value(total_val)} (average {_format_value(avg_val)})."
            )
            agg_highlight = (
                f"Total {primary_col_name} across {len(scored_rows):,} rows: "
                f"{_format_value(total_val)} (avg {_format_value(avg_val)})."
            )

        summary = (
            f"The query returned {row_count:,} rows{metric_clause}. "
            f"Highest {primary_col_name} is {max_fmt} ({max_label}) and lowest is "
            f"{min_fmt} ({min_label}). {agg_sentence}"
        )
        highlights = [
            f"Highest {primary_col_name}: {max_label} ({max_fmt}).",
            f"Lowest {primary_col_name}: {min_label} ({min_fmt}).",
            agg_highlight,
        ]
        return InsightResult(
            summary=summary,
            highlights=highlights[:3],
            mode="deterministic_fallback",
            row_count_referenced=row_count,
        )

    def synthesize(
        self,
        question: str,
        final_sql: str,
        result: ExecutionResult,
        matched_metrics: list[str] | None = None,
    ) -> InsightResult:
        """Synthesize grounded insights via Gemini, falling back deterministically on failure."""
        if self._client is None or result.row_count == 0 or not result.rows:
            return self.synthesize_offline(
                question=question,
                result=result,
                matched_metrics=matched_metrics,
            )

        prompt, shown_rows = build_insight_prompt(
            question=question,
            final_sql=final_sql,
            result=result,
            max_rows=self.max_rows_for_prompt,
            matched_metrics=matched_metrics,
        )

        try:
            raw_text = self._call_model(prompt=prompt)
            parsed = _extract_json_payload(raw_text)
            summary_raw = parsed.get("summary")
            if not isinstance(summary_raw, str) or not summary_raw.strip():
                raise ValueError("LLM insight JSON missing non-empty 'summary'.")

            highlights_raw = parsed.get("highlights", [])
            if not isinstance(highlights_raw, list):
                raise ValueError("LLM insight JSON 'highlights' must be a list.")

            highlights = [
                str(item).strip()
                for item in highlights_raw
                if isinstance(item, (str, int, float)) and str(item).strip()
            ][:3]

            return InsightResult(
                summary=summary_raw.strip(),
                highlights=highlights,
                mode="llm",
                row_count_referenced=shown_rows,
            )
        except Exception as exc:
            logger.warning(
                "Insight LLM synthesis failed; falling back to deterministic offline summary",
                extra={"error_type": type(exc).__name__, "model": self.model},
            )
            return self.synthesize_offline(
                question=question,
                result=result,
                matched_metrics=matched_metrics,
            )

    def _call_model(self, *, prompt: str) -> str:
        """Call Gemini with exponential backoff on 429/503 errors."""
        assert self._client is not None
        config = types.GenerateContentConfig(
            temperature=self.temperature,
            system_instruction=INSIGHT_SYSTEM_PROMPT,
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
                if not raw_text.strip():
                    raise ValueError("Gemini returned an empty insight response.")
                return raw_text
            except Exception as exc:
                if attempt < self.max_retries and _is_retryable_error(exc):
                    last_error = exc
                    delay = self.retry_base_delay * (2**attempt)
                    logger.warning(
                        "Retryable Gemini insight error; backing off",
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
