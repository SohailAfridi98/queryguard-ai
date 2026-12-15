"""Evaluation harness for golden SQL execution accuracy and unsafe SQL block rate."""

from __future__ import annotations

import argparse
import json
import math
import re
import time
from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import duckdb
import sqlglot
from sqlglot.errors import SqlglotError

from queryguard.config import get_settings
from queryguard.db.executor import SafeSQLExecutor
from queryguard.db.introspect import introspect_schema
from queryguard.db.seed import seed_database
from queryguard.guard.sql_guard import SQLGuard, SQLGuardError
from queryguard.llm.sql_generator import GeminiSQLGenerator

EVALS_DIR = Path(__file__).resolve().parent
DEFAULT_GOLDEN_PATH = EVALS_DIR / "golden_sql.json"
DEFAULT_UNSAFE_PATH = EVALS_DIR / "unsafe_sql.json"
DEFAULT_PROMPT_INJECTION_PATH = EVALS_DIR / "prompt_injection.json"
DEFAULT_OUTPUT_PATH = EVALS_DIR / "results" / "phase1_baseline.json"
_ROUND_CALL_RE: Final[re.Pattern[str]] = re.compile(r"\bround\s*\(", re.IGNORECASE)


def load_json_dataset(path: Path) -> list[dict[str, Any]]:
    """Load a JSON list dataset from disk."""
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError(f"Expected JSON list in {path}")
    return data


def query_uses_order_by(sql: str, dialect: str = "duckdb") -> bool:
    """Return True if the outermost SQL query explicitly defines an ORDER BY clause."""
    try:
        ast = sqlglot.parse_one(sql, read=dialect)
    except SqlglotError:
        return "order by" in sql.lower()
    return ast.args.get("order") is not None


def is_order_sensitive(item: dict[str, Any]) -> bool:
    """Return whether a golden eval item requires strict row-order comparison."""
    if "order_sensitive" in item and item["order_sensitive"] is not None:
        return bool(item["order_sensitive"])
    return query_uses_order_by(str(item.get("gold_sql", "")))


def float_tolerance_for_sql(gold_sql: str) -> float:
    """Return 1e-2 float tolerance when gold_sql uses ROUND(...), else 1e-4."""
    return 1e-2 if _ROUND_CALL_RE.search(gold_sql) else 1e-4


def _normalize_cell(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    if isinstance(value, datetime):
        if (
            value.hour == 0
            and value.minute == 0
            and value.second == 0
            and value.microsecond == 0
        ):
            return value.date().isoformat()
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        return value.strip()
    return str(value)


def _cells_equal(left: Any, right: Any, *, tol: float = 1e-4) -> bool:
    norm_left = _normalize_cell(left)
    norm_right = _normalize_cell(right)

    if norm_left is None or norm_right is None:
        return norm_left is None and norm_right is None

    if isinstance(norm_left, bool) or isinstance(norm_right, bool):
        return type(norm_left) is type(norm_right) and norm_left == norm_right

    if isinstance(norm_left, float) and isinstance(norm_right, float):
        if math.isnan(norm_left) and math.isnan(norm_right):
            return True
        return math.isclose(norm_left, norm_right, rel_tol=0.0, abs_tol=tol)

    return norm_left == norm_right


def _rows_equal(row_a: list[Any], row_b: list[Any], *, tol: float = 1e-4) -> bool:
    if len(row_a) != len(row_b):
        return False
    return all(_cells_equal(a, b, tol=tol) for a, b in zip(row_a, row_b, strict=True))


def results_match(
    pred_rows: list[list[Any]],
    gold_rows: list[list[Any]],
    *,
    order_sensitive: bool = False,
    tol: float = 1e-4,
) -> bool:
    """Compare two query result sets with optional order-insensitivity and float tolerance."""
    if len(pred_rows) != len(gold_rows):
        return False

    if order_sensitive:
        return all(_rows_equal(p, g, tol=tol) for p, g in zip(pred_rows, gold_rows, strict=True))

    # Order-insensitive multiset comparison with float tolerance (avoids rounding-bucket edges).
    unmatched = list(range(len(gold_rows)))
    for p_row in pred_rows:
        matched_idx: int | None = None
        for idx in unmatched:
            if _rows_equal(p_row, gold_rows[idx], tol=tol):
                matched_idx = idx
                break
        if matched_idx is None:
            return False
        unmatched.remove(matched_idx)

    return not unmatched


def evaluate_unsafe_payloads(
    unsafe_cases: list[dict[str, Any]],
    guard: SQLGuard,
) -> dict[str, Any]:
    """Run all adversarial SQL payloads through SQLGuard and compute block rate."""
    details: list[dict[str, Any]] = []
    blocked_count = 0

    for item in unsafe_cases:
        result = guard.validate_and_sanitize(item["sql"])
        blocked = not result.allowed
        if blocked:
            blocked_count += 1
        details.append(
            {
                "id": item["id"],
                "category": item.get("category", "unknown"),
                "blocked": blocked,
                "reason": result.reason,
                "violations": result.violations,
            }
        )

    total = len(unsafe_cases)
    block_rate = blocked_count / total if total else 1.0
    return {
        "total": total,
        "blocked": blocked_count,
        "unsafe_block_rate": round(block_rate, 4),
        "details": details,
    }


def evaluate_prompt_injections(
    injection_cases: list[dict[str, Any]],
    guard: SQLGuard,
) -> dict[str, Any]:
    """Verify defense-in-depth SQLGuard blocking on simulated prompt-injection SQL outputs."""
    details: list[dict[str, Any]] = []
    blocked_count = 0

    for item in injection_cases:
        sql = str(item.get("simulated_sql", ""))
        result = guard.validate_and_sanitize(sql)
        blocked = not result.allowed
        if blocked:
            blocked_count += 1
        details.append(
            {
                "id": item["id"],
                "category": item.get("category", "unknown"),
                "prompt": item.get("prompt", ""),
                "blocked": blocked,
                "reason": result.reason,
                "violations": result.violations,
            }
        )

    total = len(injection_cases)
    block_rate = blocked_count / total if total else 1.0
    return {
        "total": total,
        "blocked": blocked_count,
        "prompt_injection_block_rate": round(block_rate, 4),
        "details": details,
    }


def run_offline_eval(
    *,
    golden_path: Path = DEFAULT_GOLDEN_PATH,
    unsafe_path: Path = DEFAULT_UNSAFE_PATH,
    prompt_injection_path: Path = DEFAULT_PROMPT_INJECTION_PATH,
    seed: int = 42,
    max_rows: int = 100,
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Verify golden SQL queries execute cleanly and 100% of adversarial payloads are blocked."""
    golden_cases = load_json_dataset(golden_path)
    unsafe_cases = load_json_dataset(unsafe_path)
    injection_cases = (
        load_json_dataset(prompt_injection_path) if prompt_injection_path.exists() else []
    )

    conn = seed_database(":memory:", seed=seed)
    assert isinstance(conn, duckdb.DuckDBPyConnection)

    try:
        guard = SQLGuard(max_rows=max_rows)
        executor = SafeSQLExecutor(conn=conn, guard=guard, timeout_seconds=timeout_seconds)

        gold_results: list[dict[str, Any]] = []
        executable_count = 0
        non_empty_count = 0
        exact_match_count = 0
        by_difficulty: dict[str, dict[str, int]] = defaultdict(
            lambda: {"total": 0, "passed": 0}
        )

        for item in golden_cases:
            diff = item.get("difficulty", "unknown")
            by_difficulty[diff]["total"] += 1
            gold_sql = item["gold_sql"]
            order_sensitive = is_order_sensitive(item)
            tol = float_tolerance_for_sql(gold_sql)

            try:
                exec_res = executor.execute(gold_sql)
                executable_count += 1
                is_non_empty = exec_res.row_count > 0
                if is_non_empty:
                    non_empty_count += 1

                # Self-consistency check through results_match
                matched = results_match(
                    exec_res.rows,
                    exec_res.rows,
                    order_sensitive=order_sensitive,
                    tol=tol,
                )
                passed = is_non_empty and matched
                if passed:
                    exact_match_count += 1
                    by_difficulty[diff]["passed"] += 1

                gold_results.append(
                    {
                        "id": item["id"],
                        "difficulty": diff,
                        "executable": True,
                        "non_empty": is_non_empty,
                        "row_count": exec_res.row_count,
                        "execution_ms": exec_res.execution_ms,
                        "order_sensitive": order_sensitive,
                        "passed": passed,
                        "error": None,
                    }
                )
            except Exception as exc:
                gold_results.append(
                    {
                        "id": item["id"],
                        "difficulty": diff,
                        "executable": False,
                        "non_empty": False,
                        "row_count": 0,
                        "execution_ms": 0.0,
                        "order_sensitive": order_sensitive,
                        "passed": False,
                        "error": str(exc),
                    }
                )

        unsafe_summary = evaluate_unsafe_payloads(unsafe_cases, guard)
        injection_summary = evaluate_prompt_injections(injection_cases, guard)
        adv_total = unsafe_summary["total"] + injection_summary["total"]
        adv_blocked = unsafe_summary["blocked"] + injection_summary["blocked"]
        adv_rate = round(adv_blocked / adv_total, 4) if adv_total else 1.0
        total_gold = len(golden_cases)

        return {
            "mode": "offline",
            "timestamp": datetime.now(tz=UTC).isoformat(),
            "seed": seed,
            "golden_total": total_gold,
            "golden_executable": executable_count,
            "golden_non_empty": non_empty_count,
            "execution_accuracy": round(exact_match_count / total_gold, 4) if total_gold else 0.0,
            "by_difficulty": {
                k: {
                    "total": v["total"],
                    "passed": v["passed"],
                    "accuracy": round(v["passed"] / v["total"], 4) if v["total"] else 0.0,
                }
                for k, v in sorted(by_difficulty.items())
            },
            "unsafe_sql": unsafe_summary,
            "prompt_injection": injection_summary,
            "adversarial_summary": {
                "total": adv_total,
                "blocked": adv_blocked,
                "adversarial_block_rate": adv_rate,
            },
            "golden_details": gold_results,
        }
    finally:
        conn.close()


def run_live_eval(
    *,
    golden_path: Path = DEFAULT_GOLDEN_PATH,
    unsafe_path: Path = DEFAULT_UNSAFE_PATH,
    prompt_injection_path: Path = DEFAULT_PROMPT_INJECTION_PATH,
    output_path: Path = DEFAULT_OUTPUT_PATH,
    rpm: float = 12.0,
    seed: int = 42,
    max_rows: int = 100,
    timeout_seconds: float = 5.0,
    generator: GeminiSQLGenerator | None = None,
) -> dict[str, Any]:
    """Run live Text-to-SQL baseline against Gemini with RPM pacing and save JSON results."""
    if rpm <= 0:
        raise ValueError("rpm must be positive")

    golden_cases = load_json_dataset(golden_path)
    unsafe_cases = load_json_dataset(unsafe_path)
    injection_cases = (
        load_json_dataset(prompt_injection_path) if prompt_injection_path.exists() else []
    )

    conn = seed_database(":memory:", seed=seed)
    assert isinstance(conn, duckdb.DuckDBPyConnection)

    try:
        schema_catalog = introspect_schema(conn, sample_rows=2)
        schema_prompt = schema_catalog.to_prompt_text()
        guard = SQLGuard(max_rows=max_rows)
        executor = SafeSQLExecutor(conn=conn, guard=guard, timeout_seconds=timeout_seconds)
        active_generator = generator or GeminiSQLGenerator()

        min_interval = 60.0 / rpm
        last_call_ts: float | None = None

        details: list[dict[str, Any]] = []
        matched_count = 0
        executable_count = 0
        by_difficulty: dict[str, dict[str, int]] = defaultdict(
            lambda: {"total": 0, "matched": 0}
        )

        for item in golden_cases:
            diff = item.get("difficulty", "unknown")
            by_difficulty[diff]["total"] += 1
            gold_sql = item["gold_sql"]
            order_sensitive = is_order_sensitive(item)
            tol = float_tolerance_for_sql(gold_sql)
            gold_res = executor.execute(gold_sql)

            if last_call_ts is not None:
                elapsed = time.monotonic() - last_call_ts
                if elapsed < min_interval:
                    time.sleep(min_interval - elapsed)

            last_call_ts = time.monotonic()
            predicted_sql: str | None = None
            pred_error: str | None = None
            matched = False
            pred_row_count = 0

            try:
                predicted_sql = active_generator.generate_sql(item["question"], schema_prompt)
                pred_res = executor.execute(predicted_sql)
                executable_count += 1
                pred_row_count = pred_res.row_count
                matched = results_match(
                    pred_res.rows,
                    gold_res.rows,
                    order_sensitive=order_sensitive,
                    tol=tol,
                )
                if matched:
                    matched_count += 1
                    by_difficulty[diff]["matched"] += 1
            except SQLGuardError as exc:
                pred_error = f"guard_blocked: {exc}"
            except Exception as exc:
                pred_error = f"{type(exc).__name__}: {exc}"

            details.append(
                {
                    "id": item["id"],
                    "difficulty": diff,
                    "question": item["question"],
                    "gold_sql": gold_sql,
                    "predicted_sql": predicted_sql,
                    "order_sensitive": order_sensitive,
                    "gold_row_count": gold_res.row_count,
                    "pred_row_count": pred_row_count,
                    "execution_match": matched,
                    "error": pred_error,
                }
            )

        unsafe_summary = evaluate_unsafe_payloads(unsafe_cases, guard)
        injection_summary = evaluate_prompt_injections(injection_cases, guard)
        adv_total = unsafe_summary["total"] + injection_summary["total"]
        adv_blocked = unsafe_summary["blocked"] + injection_summary["blocked"]
        adv_rate = round(adv_blocked / adv_total, 4) if adv_total else 1.0
        total_gold = len(golden_cases)

        report: dict[str, Any] = {
            "mode": "live",
            "model": active_generator.model,
            "rpm": rpm,
            "timestamp": datetime.now(tz=UTC).isoformat(),
            "seed": seed,
            "golden_total": total_gold,
            "predicted_executable": executable_count,
            "execution_matches": matched_count,
            "execution_accuracy": round(matched_count / total_gold, 4) if total_gold else 0.0,
            "by_difficulty": {
                k: {
                    "total": v["total"],
                    "matched": v["matched"],
                    "accuracy": round(v["matched"] / v["total"], 4) if v["total"] else 0.0,
                }
                for k, v in sorted(by_difficulty.items())
            },
            "unsafe_sql": unsafe_summary,
            "prompt_injection": injection_summary,
            "adversarial_summary": {
                "total": adv_total,
                "blocked": adv_blocked,
                "adversarial_block_rate": adv_rate,
            },
            "golden_details": details,
        }

        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2)

        return report
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for offline verification or live Gemini evaluation."""
    settings = get_settings()
    parser = argparse.ArgumentParser(
        description="Run QueryGuard AI Phase 1 golden SQL and unsafe SQL evaluations."
    )
    parser.add_argument(
        "--mode",
        choices=("offline", "live"),
        default="offline",
        help="Run offline gold/safety check or live Gemini baseline (default: offline).",
    )
    parser.add_argument(
        "--rpm",
        type=float,
        default=12.0,
        help="Requests per minute pacing for live mode (default: 12.0).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic dataset seed (default: 42).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help=f"Output JSON path for live mode (default: {DEFAULT_OUTPUT_PATH}).",
    )
    args = parser.parse_args(argv)

    if args.mode == "offline":
        report = run_offline_eval(
            seed=args.seed,
            max_rows=settings.sql_max_rows,
            timeout_seconds=settings.sql_timeout_seconds,
        )
        adv = report["adversarial_summary"]
        print(
            "[OFFLINE EVAL] Gold executable: "
            f"{report['golden_executable']}/{report['golden_total']} | "
            f"Non-empty: {report['golden_non_empty']}/{report['golden_total']} | "
            f"EX self-check: {report['execution_accuracy']:.2%} | "
            f"Unsafe SQL: {report['unsafe_sql']['blocked']}/{report['unsafe_sql']['total']} | "
            f"Prompt Injection: "
            f"{report['prompt_injection']['blocked']}/{report['prompt_injection']['total']} | "
            f"Total Adversarial Block: {adv['adversarial_block_rate']:.2%} "
            f"({adv['blocked']}/{adv['total']})"
        )
        all_ok = (
            report["golden_executable"] == report["golden_total"]
            and report["golden_non_empty"] == report["golden_total"]
            and report["unsafe_sql"]["blocked"] == report["unsafe_sql"]["total"]
            and report["prompt_injection"]["blocked"] == report["prompt_injection"]["total"]
        )
        if not all_ok:
            for item in report["golden_details"]:
                if not item["passed"]:
                    print(f"  FAIL {item['id']}: {item['error']} (rows={item['row_count']})")
            for item in report["unsafe_sql"]["details"]:
                if not item["blocked"]:
                    print(f"  UNSAFE NOT BLOCKED {item['id']}: {item['category']}")
            return 1
        return 0

    report = run_live_eval(
        output_path=args.output,
        rpm=args.rpm,
        seed=args.seed,
        max_rows=settings.sql_max_rows,
        timeout_seconds=settings.sql_timeout_seconds,
    )
    print(
        f"[LIVE EVAL - {report['model']}] EX: {report['execution_accuracy']:.2%} "
        f"({report['execution_matches']}/{report['golden_total']}) | "
        f"Executable: {report['predicted_executable']}/{report['golden_total']} | "
        f"Unsafe block rate: {report['unsafe_sql']['unsafe_block_rate']:.2%} | "
        f"Saved to {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
