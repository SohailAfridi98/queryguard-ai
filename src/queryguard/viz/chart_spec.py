"""Deterministic auto-charting specification builder (zero LLM calls)."""

from __future__ import annotations

import math
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final, Literal

from pydantic import BaseModel, Field

from queryguard.db.executor import ExecutionResult

ChartType = Literal["kpi", "line", "bar", "scatter", "table"]

_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\d{4}-\d{2}(?:-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?)?$"
)
_QUARTER_OR_WEEK_RE: Final[re.Pattern[str]] = re.compile(
    r"^\d{4}[-/ ]?(?:Q[1-4]|W(?:0[1-9]|[1-4]\d|5[0-3]))$",
    re.IGNORECASE,
)
_TEMPORAL_NAME_KEYWORDS: Final[tuple[str, ...]] = (
    "date",
    "month",
    "year",
    "week",
    "quarter",
)
_MEASURE_NAME_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "amount",
        "arr",
        "avg",
        "average",
        "balance",
        "churn",
        "cost",
        "count",
        "csat",
        "growth",
        "hours",
        "margin",
        "mean",
        "mrr",
        "net",
        "orders",
        "pct",
        "percent",
        "percentage",
        "price",
        "profit",
        "rate",
        "ratio",
        "revenue",
        "sales",
        "score",
        "sum",
        "tickets",
        "total",
        "usd",
        "users",
        "value",
    }
)
_MAX_CHART_SERIES: Final[int] = 5
_MAX_BAR_CATEGORIES: Final[int] = 25


class ChartSpec(BaseModel):
    """JSON-safe visualization specification derived deterministically from query results."""

    chart_type: ChartType
    title: str
    x_key: str | None = None
    y_keys: list[str] = Field(default_factory=list)
    data: list[dict[str, Any]] = Field(default_factory=list)
    reason: str


def to_json_safe(value: Any) -> Any:
    """Convert a DuckDB cell value into a JSON-serializable primitive."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        num = float(value)
        return None if (math.isnan(num) or math.isinf(num)) else num
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else value
    if isinstance(value, (int, str)):
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return value.hex()
    return str(value)


def _is_numeric_value(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, (int, float, Decimal))


def _is_temporal_string(value: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return False
    return bool(_ISO_DATE_RE.match(stripped) or _QUARTER_OR_WEEK_RE.match(stripped))


def _name_has_temporal_keyword(col_name: str) -> bool:
    lowered = col_name.lower()
    return any(keyword in lowered for keyword in _TEMPORAL_NAME_KEYWORDS)


def _name_looks_like_measure(col_name: str) -> bool:
    tokens = set(re.findall(r"[a-z0-9]+", col_name.lower()))
    return bool(tokens & _MEASURE_NAME_TOKENS)


def _classify_column(
    col_name: str,
    values: list[Any],
) -> Literal["temporal", "numeric", "categorical", "unknown"]:
    """Classify a column deterministically based on non-null values and column name."""
    non_null = [v for v in values if v is not None]
    if not non_null:
        return "unknown"

    # 1. Native date/datetime objects
    if all(isinstance(v, (date, datetime)) for v in non_null):
        return "temporal"

    # 2. Temporal ISO/YYYY-MM/quarter/week strings
    if all(isinstance(v, str) and _is_temporal_string(v) for v in non_null):
        return "temporal"

    # 3. Column-name temporal hint (guarding against measure names like monthly_revenue)
    if _name_has_temporal_keyword(col_name) and not _name_looks_like_measure(col_name):
        if all(isinstance(v, str) for v in non_null):
            return "temporal"
        if all(isinstance(v, int) and not isinstance(v, bool) for v in non_null):
            return "temporal"

    # 4. Numeric columns (int, float, Decimal; excluding bool)
    if all(_is_numeric_value(v) for v in non_null):
        return "numeric"

    # 5. Categorical / string / boolean columns
    if all(isinstance(v, (str, bool)) for v in non_null):
        return "categorical"

    return "categorical"


def _humanize_column(name: str) -> str:
    return name.replace("_", " ").strip().title()


def _derive_title(question: str, x_key: str | None, y_keys: list[str], fallback: str) -> str:
    cleaned = " ".join(question.strip().split())
    if cleaned:
        if len(cleaned) > 96:
            cleaned = f"{cleaned[:93].rstrip()}..."
        return cleaned

    if y_keys and x_key:
        y_label = ", ".join(_humanize_column(k) for k in y_keys[:2])
        return f"{y_label} by {_humanize_column(x_key)}"
    if y_keys:
        return ", ".join(_humanize_column(k) for k in y_keys[:3])
    return fallback


def _rows_to_dicts(columns: list[str], rows: list[list[Any]]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for row in rows:
        record = {
            columns[idx]: to_json_safe(row[idx]) if idx < len(row) else None
            for idx in range(len(columns))
        }
        records.append(record)
    return records


def build_chart_spec(result: ExecutionResult, question: str = "") -> ChartSpec:
    """Deterministically select a visualization type and build a JSON-safe ChartSpec."""
    columns = list(result.columns)
    rows = list(result.rows)
    row_count = len(rows) if rows else result.row_count
    safe_data = _rows_to_dicts(columns, rows) if columns and rows else []

    # Rule 1: Empty result -> table
    if row_count == 0 or not columns or not rows:
        return ChartSpec(
            chart_type="table",
            title=_derive_title(question, None, [], "Query Results"),
            x_key=None,
            y_keys=[],
            data=[],
            reason="Empty result set (0 rows); rendering an empty table.",
        )

    temporal_cols: list[str] = []
    numeric_cols: list[str] = []
    categorical_cols: list[str] = []
    unknown_cols: list[str] = []

    for col_idx, col_name in enumerate(columns):
        col_values = [row[col_idx] if col_idx < len(row) else None for row in rows]
        kind = _classify_column(col_name, col_values)
        if kind == "temporal":
            temporal_cols.append(col_name)
        elif kind == "numeric":
            numeric_cols.append(col_name)
        elif kind == "categorical":
            categorical_cols.append(col_name)
        else:
            unknown_cols.append(col_name)

    non_numeric_cols = temporal_cols + categorical_cols + unknown_cols

    # Rule 2: Single row with 1-3 numeric columns (and no multi-row dimension) -> kpi
    if row_count == 1 and 1 <= len(numeric_cols) <= 3 and len(non_numeric_cols) <= 1:
        x_key = non_numeric_cols[0] if non_numeric_cols else None
        return ChartSpec(
            chart_type="kpi",
            title=_derive_title(question, x_key, numeric_cols, "Key Metric Summary"),
            x_key=x_key,
            y_keys=numeric_cols,
            data=safe_data,
            reason=(
                f"Single-row result with {len(numeric_cols)} numeric metric(s); "
                "best displayed as a KPI card."
            ),
        )

    # Rule 3: >= 2 rows with 1 temporal column + >= 1 numeric column -> line
    if (
        row_count >= 2
        and len(temporal_cols) == 1
        and 1 <= len(numeric_cols) <= _MAX_CHART_SERIES
        and len(categorical_cols) == 0
        and len(unknown_cols) == 0
    ):
        x_key = temporal_cols[0]
        return ChartSpec(
            chart_type="line",
            title=_derive_title(question, x_key, numeric_cols, "Trend Over Time"),
            x_key=x_key,
            y_keys=numeric_cols,
            data=safe_data,
            reason=(
                f"Time-series data with {row_count} rows, temporal axis '{x_key}', "
                f"and {len(numeric_cols)} numeric series; rendering a line chart."
            ),
        )

    # Rule 4: 2..25 rows with 1 categorical column + >= 1 numeric column -> bar
    if (
        2 <= row_count <= _MAX_BAR_CATEGORIES
        and len(categorical_cols) == 1
        and 1 <= len(numeric_cols) <= _MAX_CHART_SERIES
        and len(temporal_cols) == 0
        and len(unknown_cols) == 0
    ):
        x_key = categorical_cols[0]
        return ChartSpec(
            chart_type="bar",
            title=_derive_title(question, x_key, numeric_cols, "Category Comparison"),
            x_key=x_key,
            y_keys=numeric_cols,
            data=safe_data,
            reason=(
                f"Categorical comparison with {row_count} categories on '{x_key}' "
                f"and {len(numeric_cols)} numeric series; rendering a bar chart."
            ),
        )

    # Rule 5: >= 3 rows with >= 2 numeric columns and no temporal/categorical axis -> scatter
    if (
        row_count >= 3
        and 2 <= len(numeric_cols) <= _MAX_CHART_SERIES
        and len(temporal_cols) == 0
        and len(categorical_cols) == 0
        and len(unknown_cols) == 0
    ):
        x_key = numeric_cols[0]
        y_keys = numeric_cols[1:]
        return ChartSpec(
            chart_type="scatter",
            title=_derive_title(question, x_key, y_keys, "Numeric Correlation"),
            x_key=x_key,
            y_keys=y_keys,
            data=safe_data,
            reason=(
                f"Numeric-only dataset with {row_count} rows and {len(numeric_cols)} numeric "
                f"columns; plotting '{y_keys[0]}' vs '{x_key}' as a scatter chart."
            ),
        )

    # Rule 6: Fallback -> table
    if not numeric_cols:
        reason = "Result contains no numeric columns; rendering as a table."
    elif len(categorical_cols) == 1 and row_count > _MAX_BAR_CATEGORIES:
        reason = (
            f"Categorical result has {row_count} rows (exceeds {_MAX_BAR_CATEGORIES}-category "
            "bar chart limit); rendering as a table."
        )
    else:
        reason = (
            f"Wide or multi-dimensional result ({row_count} rows, {len(columns)} columns); "
            "rendering as a table."
        )

    return ChartSpec(
        chart_type="table",
        title=_derive_title(question, None, numeric_cols, "Query Results"),
        x_key=None,
        y_keys=[],
        data=safe_data,
        reason=reason,
    )
