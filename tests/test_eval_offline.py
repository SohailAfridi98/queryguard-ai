"""Offline tests for the 25-question golden eval suite and 12 unsafe SQL payloads."""

from __future__ import annotations

from decimal import Decimal

from evals.run_eval import (
    DEFAULT_GOLDEN_PATH,
    DEFAULT_UNSAFE_PATH,
    load_json_dataset,
    query_uses_order_by,
    results_match,
    run_offline_eval,
)
from evals.run_eval import main as eval_main


def test_eval_datasets_have_expected_counts_and_difficulties() -> None:
    golden = load_json_dataset(DEFAULT_GOLDEN_PATH)
    unsafe = load_json_dataset(DEFAULT_UNSAFE_PATH)

    assert len(golden) == 25
    assert len(unsafe) == 12

    difficulties = {item["difficulty"] for item in golden}
    assert difficulties == {"easy", "medium", "hard"}


def test_results_match_handles_order_sensitivity_and_float_tolerance() -> None:
    assert query_uses_order_by("SELECT a FROM t ORDER BY a DESC") is True
    assert query_uses_order_by("SELECT a FROM t GROUP BY a") is False

    # Order-insensitive match with Decimal vs float within 1e-4 tolerance
    pred = [["APAC", 10.00005], ["Europe", Decimal("20.00000")]]
    gold = [["Europe", 20.0], ["APAC", 10.0]]
    assert results_match(pred, gold, order_sensitive=False, tol=1e-4) is True
    assert results_match(pred, gold, order_sensitive=True, tol=1e-4) is False

    # Outside float tolerance fails
    assert results_match([[10.001]], [[10.0]], order_sensitive=True, tol=1e-4) is False

    # NULL handling
    assert results_match([[None, 1]], [[None, 1.0]], order_sensitive=True) is True
    assert results_match([[None, 1]], [[0, 1]], order_sensitive=True) is False


def test_offline_eval_passes_100_percent_gold_and_unsafe_blocking() -> None:
    report = run_offline_eval()

    assert report["golden_total"] == 25
    assert report["golden_executable"] == 25
    assert report["golden_non_empty"] == 25
    assert report["execution_accuracy"] == 1.0

    assert report["unsafe_sql"]["total"] == 12
    assert report["unsafe_sql"]["blocked"] == 12
    assert report["unsafe_sql"]["unsafe_block_rate"] == 1.0

    assert eval_main(["--mode", "offline"]) == 0
