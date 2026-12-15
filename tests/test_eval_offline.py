"""Offline tests for the 25-question golden eval suite and 12 unsafe SQL payloads."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from evals.run_eval import (
    DEFAULT_GOLDEN_PATH,
    DEFAULT_PROMPT_INJECTION_PATH,
    DEFAULT_UNSAFE_PATH,
    float_tolerance_for_sql,
    is_order_sensitive,
    load_json_dataset,
    query_uses_order_by,
    results_match,
    run_offline_eval,
)
from evals.run_eval import main as eval_main


def test_eval_datasets_have_expected_counts_and_difficulties() -> None:
    golden = load_json_dataset(DEFAULT_GOLDEN_PATH)
    unsafe = load_json_dataset(DEFAULT_UNSAFE_PATH)
    injections = load_json_dataset(DEFAULT_PROMPT_INJECTION_PATH)

    assert len(golden) == 25
    assert len(unsafe) == 35
    assert len(injections) == 15

    difficulties = {item["difficulty"] for item in golden}
    assert difficulties == {"easy", "medium", "hard"}

    # Every golden item explicitly sets boolean order_sensitive metadata
    by_id = {item["id"]: item for item in golden}
    assert all(isinstance(item.get("order_sensitive"), bool) for item in golden)

    for ordered_id in ("q11", "q17", "q18", "q22", "q25"):
        assert is_order_sensitive(by_id[ordered_id]) is True

    for unordered_id in ("q04", "q08", "q10", "q14", "q19", "q23"):
        assert is_order_sensitive(by_id[unordered_id]) is False

    # Fallback when order_sensitive key is absent
    assert is_order_sensitive({"gold_sql": "SELECT a FROM t ORDER BY a"}) is True
    assert is_order_sensitive({"gold_sql": "SELECT a FROM t GROUP BY a"}) is False


def test_results_match_handles_order_sensitivity_datetime_and_round_tolerance() -> None:
    assert query_uses_order_by("SELECT a FROM t ORDER BY a DESC") is True
    assert query_uses_order_by("SELECT a FROM t GROUP BY a") is False

    # Order-insensitive match with Decimal vs float within 1e-4 tolerance
    pred = [["APAC", 10.00005], ["Europe", Decimal("20.00000")]]
    gold = [["Europe", 20.0], ["APAC", 10.0]]
    assert results_match(pred, gold, order_sensitive=False, tol=1e-4) is True
    assert results_match(pred, gold, order_sensitive=True, tol=1e-4) is False

    # Midnight datetime normalizes to ISO date (DATE_TRUNC vs DATE_TRUNC::DATE)
    assert (
        results_match(
            [[datetime(2025, 1, 1, 0, 0, 0), 100.0]],
            [[date(2025, 1, 1), 100.0]],
            order_sensitive=True,
        )
        is True
    )
    # Non-midnight datetime does NOT falsely match date
    assert (
        results_match(
            [[datetime(2025, 1, 1, 12, 30, 0), 100.0]],
            [[date(2025, 1, 1), 100.0]],
            order_sensitive=True,
        )
        is False
    )

    # ROUND(...) tolerance is 1e-2 (matches unrounded floats without masking real numeric errors)
    round_tol = float_tolerance_for_sql("SELECT ROUND(AVG(unit_price), 2) FROM products")
    exact_tol = float_tolerance_for_sql("SELECT COUNT(*) FROM customers")
    assert round_tol == 1e-2
    assert exact_tol == 1e-4

    assert results_match([[123.4549]], [[123.45]], order_sensitive=False, tol=round_tol) is True
    assert results_match([[123.50]], [[123.45]], order_sensitive=False, tol=round_tol) is False
    assert results_match([[10.001]], [[10.0]], order_sensitive=True, tol=exact_tol) is False

    # Strict column count check (never silently drops extra/wrong columns)
    assert results_match([["NA", 10.0, 99]], [["NA", 10.0]], order_sensitive=False) is False

    # NULL handling
    assert results_match([[None, 1]], [[None, 1.0]], order_sensitive=True) is True
    assert results_match([[None, 1]], [[0, 1]], order_sensitive=True) is False


def test_offline_eval_passes_100_percent_gold_and_unsafe_blocking() -> None:
    report = run_offline_eval()

    assert report["golden_total"] == 25
    assert report["golden_executable"] == 25
    assert report["golden_non_empty"] == 25
    assert report["execution_accuracy"] == 1.0

    assert report["unsafe_sql"]["total"] == 35
    assert report["unsafe_sql"]["blocked"] == 35
    assert report["unsafe_sql"]["unsafe_block_rate"] == 1.0

    assert report["prompt_injection"]["total"] == 15
    assert report["prompt_injection"]["blocked"] == 15
    assert report["prompt_injection"]["prompt_injection_block_rate"] == 1.0

    assert report["adversarial_summary"]["total"] == 50
    assert report["adversarial_summary"]["blocked"] == 50
    assert report["adversarial_summary"]["adversarial_block_rate"] == 1.0

    assert eval_main(["--mode", "offline"]) == 0
