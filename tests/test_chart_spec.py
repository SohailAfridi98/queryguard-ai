"""Offline tests for deterministic auto-charting spec builder."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal

from queryguard.db.executor import ExecutionResult
from queryguard.viz.chart_spec import build_chart_spec


def _make_result(columns: list[str], rows: list[list[object]]) -> ExecutionResult:
    return ExecutionResult(
        columns=columns,
        rows=rows,
        row_count=len(rows),
        execution_ms=1.25,
        sanitized_sql="SELECT 1 LIMIT 100",
    )


def test_empty_result_returns_table() -> None:
    spec = build_chart_spec(_make_result(["region", "revenue"], []), question="Revenue by region")

    assert spec.chart_type == "table"
    assert spec.x_key is None
    assert spec.y_keys == []
    assert spec.data == []
    assert "0 rows" in spec.reason.lower() or "empty" in spec.reason.lower()


def test_single_row_numeric_returns_kpi() -> None:
    result = _make_result(
        ["total_mrr", "active_customers"],
        [[Decimal("124500.50"), 42]],
    )
    spec = build_chart_spec(result, question="What is total active MRR?")

    assert spec.chart_type == "kpi"
    assert spec.x_key is None
    assert spec.y_keys == ["total_mrr", "active_customers"]
    assert spec.data == [{"total_mrr": 124500.5, "active_customers": 42}]
    # Ensure strict JSON serialization
    assert json.loads(spec.model_dump_json())["chart_type"] == "kpi"


def test_temporal_date_objects_and_iso_strings_return_line() -> None:
    native_dates = _make_result(
        ["order_date", "revenue_usd"],
        [
            [date(2025, 1, 1), Decimal("1000.25")],
            [datetime(2025, 2, 1, 12, 30, 0), Decimal("1500.75")],
            [date(2025, 3, 1), None],
        ],
    )
    spec = build_chart_spec(native_dates, question="Monthly revenue trend")

    assert spec.chart_type == "line"
    assert spec.x_key == "order_date"
    assert spec.y_keys == ["revenue_usd"]
    assert spec.data == [
        {"order_date": "2025-01-01", "revenue_usd": 1000.25},
        {"order_date": "2025-02-01T12:30:00", "revenue_usd": 1500.75},
        {"order_date": "2025-03-01", "revenue_usd": None},
    ]

    ym_strings = _make_result(
        ["period", "mrr_usd"],
        [["2025-01", 4000.0], ["2025-02", 4500.0]],
    )
    ym_spec = build_chart_spec(ym_strings)
    assert ym_spec.chart_type == "line"
    assert ym_spec.x_key == "period"
    assert ym_spec.y_keys == ["mrr_usd"]

    named_year = _make_result(
        ["fiscal_year", "arr_usd"],
        [[2023, 100000], [2024, 150000], [2025, 210000]],
    )
    year_spec = build_chart_spec(named_year)
    assert year_spec.chart_type == "line"
    assert year_spec.x_key == "fiscal_year"
    assert year_spec.y_keys == ["arr_usd"]


def test_categorical_comparison_returns_bar_and_monthly_revenue_stays_numeric() -> None:
    result = _make_result(
        ["region", "monthly_revenue", "order_count"],
        [
            ["EMEA", Decimal("45000.00"), 120],
            ["NA", Decimal("62000.50"), 185],
            ["APAC", Decimal("31000.25"), 90],
        ],
    )
    spec = build_chart_spec(result, question="Monthly revenue and orders by region")

    assert spec.chart_type == "bar"
    assert spec.x_key == "region"
    assert spec.y_keys == ["monthly_revenue", "order_count"]
    assert spec.data[1]["monthly_revenue"] == 62000.5


def test_over_25_categories_falls_back_to_table() -> None:
    rows = [[f"Company {i}", float(i * 100)] for i in range(1, 27)]
    spec = build_chart_spec(_make_result(["company_name", "mrr_usd"], rows))

    assert spec.chart_type == "table"
    assert spec.x_key is None
    assert spec.y_keys == []
    assert len(spec.data) == 26


def test_numeric_only_multi_row_returns_scatter() -> None:
    result = _make_result(
        ["tickets_opened", "csat_score"],
        [[5, 4.8], [12, 4.1], [25, 3.2], [40, 2.5]],
    )
    spec = build_chart_spec(result, question="Ticket volume vs CSAT score")

    assert spec.chart_type == "scatter"
    assert spec.x_key == "tickets_opened"
    assert spec.y_keys == ["csat_score"]
    assert len(spec.data) == 4


def test_all_text_and_wide_tables_return_table() -> None:
    text_only = _make_result(
        ["company_name", "region", "segment"],
        [["Acme", "NA", "Enterprise"], ["Globex", "EMEA", "Mid-Market"]],
    )
    assert build_chart_spec(text_only).chart_type == "table"

    wide = _make_result(
        ["region", "m1", "m2", "m3", "m4", "m5", "m6"],
        [["NA", 1, 2, 3, 4, 5, 6], ["EMEA", 2, 3, 4, 5, 6, 7]],
    )
    assert build_chart_spec(wide).chart_type == "table"
