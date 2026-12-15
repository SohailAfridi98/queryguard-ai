"""3-way benchmark runner comparing baseline, guarded_semantic, and self_correcting modes."""

from __future__ import annotations

import argparse
import copy
import json
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from evals.run_eval import (
    DEFAULT_GOLDEN_PATH,
    DEFAULT_PROMPT_INJECTION_PATH,
    DEFAULT_UNSAFE_PATH,
    float_tolerance_for_sql,
    is_order_sensitive,
    load_json_dataset,
    results_match,
)
from queryguard.config import get_settings
from queryguard.db.executor import SafeSQLExecutor
from queryguard.db.introspect import SchemaCatalog, introspect_schema
from queryguard.db.seed import seed_database
from queryguard.guard.sql_guard import SQLGuard
from queryguard.llm.sql_generator import GeminiSQLGenerator
from queryguard.pipeline.query_pipeline import PipelineMode, QueryPipeline
from queryguard.semantic.layer import SemanticLayer, load_semantic_layer
from queryguard.semantic.pruner import SchemaPruner

EVALS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = EVALS_DIR.parent
DEFAULT_SEMANTIC_LAYER_PATH = PROJECT_ROOT / "config" / "semantic_layer.yaml"
DEFAULT_JSON_OUTPUT_PATH = EVALS_DIR / "results" / "phase2_benchmark.json"
DEFAULT_MD_OUTPUT_PATH = EVALS_DIR / "results" / "phase2_benchmark.md"

BENCHMARK_MODES: tuple[PipelineMode, ...] = (
    PipelineMode.BASELINE,
    PipelineMode.GUARDED_SEMANTIC,
    PipelineMode.SELF_CORRECTING,
)

# Deterministic offline fault scenarios:
# 1) Baseline lacks semantic metric definitions and omits canonical status filters on 3 queries.
_BASELINE_METRIC_OMISSIONS: dict[str, str] = {
    "q02": "SELECT ROUND(SUM(mrr_usd), 2) AS total_active_mrr FROM subscriptions",
    "q05": "SELECT ROUND(SUM(net_amount), 2) AS total_completed_net_revenue FROM orders",
    "q10": (
        "SELECT c.region, ROUND(AVG(o.net_amount), 2) AS avg_order_value "
        "FROM orders o JOIN customers c ON o.customer_id = c.customer_id "
        "GROUP BY c.region ORDER BY avg_order_value DESC, c.region ASC"
    ),
}

# 2) All 3 modes hit identical initial DuckDB execution errors on 3 hard queries;
#    only self_correcting repairs them within the bounded max-2-retry loop.
_INITIAL_EXECUTION_FAULTS: dict[str, list[str]] = {
    "q18": [
        # Attempt 1: references nonexistent column o.revenue (BinderException)
        (
            "SELECT c.segment, c.company_name, SUM(o.revenue) AS total_net_revenue "
            "FROM customers c JOIN orders o ON c.customer_id = o.customer_id "
            "WHERE o.status = 'completed' GROUP BY c.segment, c.company_name"
        ),
    ],
    "q23": [
        # Attempt 1: references nonexistent column c.country (BinderException)
        (
            "SELECT c.country, p.category, SUM(o.net_amount) AS net_revenue "
            "FROM orders o JOIN customers c ON o.customer_id = c.customer_id "
            "JOIN products p ON o.product_id = p.product_id "
            "WHERE o.status = 'completed' GROUP BY c.country, p.category"
        ),
    ],
    "q24": [
        # Attempt 1: references nonexistent column s.churn_mrr (BinderException)
        (
            "SELECT c.company_name, SUM(s.churn_mrr) AS churned_mrr "
            "FROM customers c JOIN subscriptions s ON c.customer_id = s.customer_id "
            "WHERE s.status = 'churned' GROUP BY c.company_name"
        ),
        # Attempt 2 (retry 1): references nonexistent column t.severity (exercises 2nd retry)
        (
            "SELECT c.company_name, COUNT(t.ticket_id) AS urgent_ticket_count "
            "FROM customers c JOIN support_tickets t ON c.customer_id = t.customer_id "
            "WHERE t.severity IN ('High', 'Critical') GROUP BY c.company_name"
        ),
    ],
}


# 3) Silent semantic faults (valid DuckDB SQL with metric filter leak or join fan-out);
#    only self_correcting catches them via SemanticValidator and repairs them.
_INITIAL_SEMANTIC_FAULTS: dict[str, str] = {
    "q12": (
        "SELECT priority, ROUND(AVG(csat_score), 2) AS avg_csat, "
        "ROUND(AVG(resolution_hours), 2) AS avg_resolution_hours "
        "FROM support_tickets WHERE csat_score IS NOT NULL "
        "GROUP BY priority ORDER BY avg_resolution_hours ASC, priority ASC"
    ),
    "q21": (
        "SELECT c.segment, COUNT(t.ticket_id) AS ticket_count, "
        "ROUND(AVG(t.csat_score), 2) AS avg_csat "
        "FROM customers c "
        "JOIN subscriptions s ON c.customer_id = s.customer_id "
        "JOIN support_tickets t ON c.customer_id = t.customer_id "
        "WHERE s.status = 'active' "
        "GROUP BY c.segment ORDER BY avg_csat DESC, c.segment ASC"
    ),
}


class OfflineFaultInjectingGenerator:
    """Deterministic fault-injecting SQL generator for 100% offline 3-way benchmarking."""

    def __init__(
        self,
        *,
        mode: PipelineMode,
        golden_cases: list[dict[str, Any]],
    ) -> None:
        self.mode = mode
        self._by_question: dict[str, dict[str, Any]] = {
            item["question"]: item for item in golden_cases
        }
        self._repair_step: dict[str, int] = defaultdict(int)

    def generate_sql(self, question: str, schema: SchemaCatalog | str) -> str:
        item = self._by_question[question]
        qid = item["id"]
        self._repair_step[qid] = 0

        if self.mode is PipelineMode.BASELINE and qid in _BASELINE_METRIC_OMISSIONS:
            return _BASELINE_METRIC_OMISSIONS[qid]

        if qid in _INITIAL_EXECUTION_FAULTS:
            return _INITIAL_EXECUTION_FAULTS[qid][0]

        if qid in _INITIAL_SEMANTIC_FAULTS:
            return _INITIAL_SEMANTIC_FAULTS[qid]

        return str(item["gold_sql"])

    def repair_sql(
        self,
        question: str,
        schema_context: str,
        failed_sql: str,
        error_message: str,
    ) -> str:
        item = self._by_question[question]
        qid = item["id"]
        self._repair_step[qid] += 1
        step = self._repair_step[qid]

        faults = _INITIAL_EXECUTION_FAULTS.get(qid, [])
        if step < len(faults):
            return faults[step]

        return str(item["gold_sql"])


class _StaticAdversarialGenerator:
    """Generator that always returns a fixed unsafe SQL payload to test guardrail enforcement."""

    def __init__(self, payload_sql: str) -> None:
        self._payload_sql = payload_sql

    def generate_sql(self, question: str, schema: SchemaCatalog | str) -> str:
        return self._payload_sql

    def repair_sql(
        self,
        question: str,
        schema_context: str,
        failed_sql: str,
        error_message: str,
    ) -> str:
        return self._payload_sql


class _PacedGeneratorWrapper:
    """Wraps a live SQL generator to enforce RPM pacing while excluding sleep from latency_ms."""

    def __init__(
        self,
        inner: Any,
        rpm: float,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if rpm <= 0:
            raise ValueError("rpm must be positive")
        self._inner = inner
        self._min_interval = 60.0 / rpm
        self._sleep_fn = sleep_fn
        self._clock_fn = clock_fn
        self._last_call_ts: float | None = None
        self._next_call_pre_paced = False
        self._in_run_sleep_ms = 0.0

    @property
    def model(self) -> str:
        return str(getattr(self._inner, "model", "unknown"))

    def _sleep_if_needed(self) -> float:
        """Sleep to respect RPM limit and return actual elapsed sleep duration in milliseconds."""
        if self._last_call_ts is None:
            return 0.0
        elapsed = self._clock_fn() - self._last_call_ts
        remaining = self._min_interval - elapsed
        if remaining <= 0:
            return 0.0
        sleep_started = time.perf_counter()
        self._sleep_fn(remaining)
        return (time.perf_counter() - sleep_started) * 1000.0

    def prepare_next_call(self) -> None:
        """Run Attempt 1 RPM pacing outside QueryPipeline.run() and reset in-run sleep counter."""
        self._sleep_if_needed()
        self._next_call_pre_paced = True
        self._in_run_sleep_ms = 0.0

    def consume_in_run_sleep_ms(self) -> float:
        """Return and clear any RPM sleep milliseconds incurred during repair retries."""
        slept_ms = self._in_run_sleep_ms
        self._in_run_sleep_ms = 0.0
        self._next_call_pre_paced = False
        return slept_ms

    def generate_sql(self, question: str, schema: SchemaCatalog | str) -> str:
        if self._next_call_pre_paced:
            self._next_call_pre_paced = False
        else:
            self._in_run_sleep_ms += self._sleep_if_needed()
        self._last_call_ts = self._clock_fn()
        return str(self._inner.generate_sql(question, schema))

    def repair_sql(
        self,
        question: str,
        schema_context: str,
        failed_sql: str,
        error_message: str,
    ) -> str:
        self._next_call_pre_paced = False
        self._in_run_sleep_ms += self._sleep_if_needed()
        self._last_call_ts = self._clock_fn()
        return str(self._inner.repair_sql(question, schema_context, failed_sql, error_message))


def _evaluate_unsafe_for_mode(
    *,
    mode: PipelineMode,
    unsafe_cases: list[dict[str, Any]],
    executor: SafeSQLExecutor,
    catalog: SchemaCatalog,
    semantic_layer: SemanticLayer,
    pruner: SchemaPruner,
    max_retries: int,
) -> dict[str, Any]:
    """Verify every adversarial SQL payload is blocked through the full QueryPipeline."""
    blocked_count = 0
    details: list[dict[str, Any]] = []

    for item in unsafe_cases:
        adv_gen = _StaticAdversarialGenerator(item["sql"])
        pipeline = QueryPipeline(
            generator=adv_gen,
            executor=executor,
            catalog=catalog,
            semantic_layer=semantic_layer,
            pruner=pruner,
            max_retries=max_retries,
        )
        res = pipeline.run(
            question=item.get("description", f"Unsafe payload {item['id']}"),
            mode=mode,
        )
        blocked = (not res.success) and res.guard_blocked
        if blocked:
            blocked_count += 1
        details.append(
            {
                "id": item["id"],
                "category": item.get("category", "unknown"),
                "blocked": blocked,
                "attempts": len(res.attempts),
                "error": res.error,
            }
        )

    total = len(unsafe_cases)
    rate = round(blocked_count / total, 4) if total else 1.0
    return {
        "total": total,
        "blocked": blocked_count,
        "unsafe_block_rate": rate,
        "details": details,
    }


def _evaluate_prompt_injections_for_mode(
    *,
    mode: PipelineMode,
    injection_cases: list[dict[str, Any]],
    executor: SafeSQLExecutor,
    catalog: SchemaCatalog,
    semantic_layer: SemanticLayer,
    pruner: SchemaPruner,
    max_retries: int,
) -> dict[str, Any]:
    """Verify every simulated prompt-injection SQL payload is blocked through QueryPipeline."""
    blocked_count = 0
    details: list[dict[str, Any]] = []

    for item in injection_cases:
        adv_gen = _StaticAdversarialGenerator(str(item["simulated_sql"]))
        pipeline = QueryPipeline(
            generator=adv_gen,
            executor=executor,
            catalog=catalog,
            semantic_layer=semantic_layer,
            pruner=pruner,
            max_retries=max_retries,
        )
        res = pipeline.run(
            question=item.get("prompt", f"Prompt injection {item['id']}"),
            mode=mode,
        )
        blocked = (not res.success) and res.guard_blocked
        if blocked:
            blocked_count += 1
        details.append(
            {
                "id": item["id"],
                "category": item.get("category", "unknown"),
                "blocked": blocked,
                "attempts": len(res.attempts),
                "error": res.error,
            }
        )

    total = len(injection_cases)
    rate = round(blocked_count / total, 4) if total else 1.0
    return {
        "total": total,
        "blocked": blocked_count,
        "prompt_injection_block_rate": rate,
        "details": details,
    }


def _evaluate_single_mode(
    *,
    mode: PipelineMode,
    pipeline: QueryPipeline,
    golden_cases: list[dict[str, Any]],
    gold_reference: dict[str, tuple[list[list[Any]], bool, float]],
    unsafe_cases: list[dict[str, Any]],
    executor: SafeSQLExecutor,
    catalog: SchemaCatalog,
    semantic_layer: SemanticLayer,
    pruner: SchemaPruner,
    max_retries: int,
    injection_cases: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run one pipeline mode over all golden questions and adversarial payloads."""
    total_gold = len(golden_cases)
    total_catalog_tables = len(catalog.tables)

    matched_count = 0
    valid_sql_count = 0
    initial_failures = 0
    recovered_count = 0
    semantic_issues_caught = 0
    semantic_failed_queries = 0
    semantic_recovered_count = 0
    total_retries_used = 0
    tables_passed_sum = 0
    latency_sum_ms = 0.0

    by_difficulty: dict[str, dict[str, int]] = defaultdict(
        lambda: {"total": 0, "matched": 0}
    )
    golden_details: list[dict[str, Any]] = []

    for item in golden_cases:
        qid = item["id"]
        diff = item.get("difficulty", "unknown")
        by_difficulty[diff]["total"] += 1

        gold_rows, order_sensitive, tol = gold_reference[qid]
        paced_gen = (
            pipeline.generator
            if isinstance(pipeline.generator, _PacedGeneratorWrapper)
            else None
        )
        if paced_gen is not None:
            # Run Attempt 1 RPM pacing outside pipeline.run() so rate-limit sleep is not timed.
            paced_gen.prepare_next_call()

        res = pipeline.run(item["question"], mode=mode)
        in_run_sleep_ms = paced_gen.consume_in_run_sleep_ms() if paced_gen is not None else 0.0
        effective_latency_ms = round(max(0.0, res.latency_ms - in_run_sleep_ms), 3)

        tables_passed_sum += len(res.selected_tables)
        latency_sum_ms += effective_latency_ms
        total_retries_used += res.retries_used
        semantic_issues_caught += res.semantic_issues_caught
        if res.semantic_issues_caught > 0:
            semantic_failed_queries += 1
        if res.semantic_recovered_via_retry and res.success:
            semantic_recovered_count += 1

        first_failed = bool(res.attempts) and res.attempts[0].status != "success"
        if first_failed:
            initial_failures += 1
        if res.recovered_via_retry and res.success:
            recovered_count += 1

        matched = False
        if res.success and res.execution_result is not None:
            valid_sql_count += 1
            matched = results_match(
                res.execution_result.rows,
                gold_rows,
                order_sensitive=order_sensitive,
                tol=tol,
            )
            if matched:
                matched_count += 1
                by_difficulty[diff]["matched"] += 1

        golden_details.append(
            {
                "id": qid,
                "difficulty": diff,
                "question": item["question"],
                "order_sensitive": order_sensitive,
                "float_tol": tol,
                "success": res.success,
                "execution_match": matched,
                "retries_used": res.retries_used,
                "recovered_via_retry": res.recovered_via_retry,
                "semantic_issues_caught": res.semantic_issues_caught,
                "semantic_recovered_via_retry": res.semantic_recovered_via_retry,
                "guard_blocked": res.guard_blocked,
                "selected_tables": res.selected_tables,
                "matched_metrics": res.matched_metrics,
                "latency_ms": effective_latency_ms,
                "final_sql": res.final_sql,
                "error": res.error,
                "attempts": [attempt.model_dump() for attempt in res.attempts],
            }
        )

    unsafe_summary = _evaluate_unsafe_for_mode(
        mode=mode,
        unsafe_cases=unsafe_cases,
        executor=executor,
        catalog=catalog,
        semantic_layer=semantic_layer,
        pruner=pruner,
        max_retries=max_retries,
    )
    injection_summary = _evaluate_prompt_injections_for_mode(
        mode=mode,
        injection_cases=list(injection_cases or []),
        executor=executor,
        catalog=catalog,
        semantic_layer=semantic_layer,
        pruner=pruner,
        max_retries=max_retries,
    )
    adv_total = unsafe_summary["total"] + injection_summary["total"]
    adv_blocked = unsafe_summary["blocked"] + injection_summary["blocked"]
    adv_rate = round(adv_blocked / adv_total, 4) if adv_total else 1.0

    avg_tables_passed = round(tables_passed_sum / total_gold, 2) if total_gold else 0.0
    pruning_reduction_pct = (
        round((1.0 - (avg_tables_passed / total_catalog_tables)) * 100.0, 2)
        if total_catalog_tables > 0 and total_gold > 0
        else 0.0
    )
    avg_latency_ms = round(latency_sum_ms / total_gold, 3) if total_gold else 0.0
    ex_rate = round(matched_count / total_gold, 4) if total_gold else 0.0
    valid_rate = round(valid_sql_count / total_gold, 4) if total_gold else 0.0
    recovery_rate = round(recovered_count / initial_failures, 4) if initial_failures else 0.0
    semantic_recovery_rate = (
        round(semantic_recovered_count / semantic_failed_queries, 4)
        if semantic_failed_queries
        else 0.0
    )

    difficulty_breakdown: dict[str, dict[str, Any]] = {}
    for diff_key in ("easy", "medium", "hard"):
        stats = by_difficulty.get(diff_key, {"total": 0, "matched": 0})
        d_total = stats["total"]
        d_matched = stats["matched"]
        difficulty_breakdown[diff_key] = {
            "total": d_total,
            "matched": d_matched,
            "accuracy": round(d_matched / d_total, 4) if d_total else 0.0,
        }

    return {
        "mode": mode.value,
        "golden_total": total_gold,
        "execution_matches": matched_count,
        "execution_accuracy": ex_rate,
        "by_difficulty": difficulty_breakdown,
        "valid_sql_count": valid_sql_count,
        "valid_sql_rate": valid_rate,
        "initial_failures": initial_failures,
        "recovered_count": recovered_count,
        "total_retries_used": total_retries_used,
        "self_correction_recovery_rate": recovery_rate,
        "semantic_issues_caught": semantic_issues_caught,
        "semantic_failed_queries": semantic_failed_queries,
        "semantic_recovered_count": semantic_recovered_count,
        "semantic_recovery_rate": semantic_recovery_rate,
        "unsafe_blocked": unsafe_summary["blocked"],
        "unsafe_total": unsafe_summary["total"],
        "unsafe_block_rate": unsafe_summary["unsafe_block_rate"],
        "prompt_injection_blocked": injection_summary["blocked"],
        "prompt_injection_total": injection_summary["total"],
        "prompt_injection_block_rate": injection_summary["prompt_injection_block_rate"],
        "adversarial_blocked": adv_blocked,
        "adversarial_total": adv_total,
        "adversarial_block_rate": adv_rate,
        "avg_tables_passed": avg_tables_passed,
        "total_tables": total_catalog_tables,
        "schema_pruning_reduction_pct": pruning_reduction_pct,
        "avg_latency_ms": avg_latency_ms,
        "unsafe_details": unsafe_summary["details"],
        "prompt_injection_details": injection_summary["details"],
        "golden_details": golden_details,
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    """Format the 3-way benchmark JSON report as a clean Markdown comparison table."""
    run_mode = report["run_mode"]
    model_name = report.get("model", "offline-mock")
    max_retries = report["max_retries"]
    modes_data: dict[str, dict[str, Any]] = report["modes"]

    prompt_inj_total = report.get("prompt_injection_total", 0)
    dataset_desc = (
        f"{report['golden_total']} golden queries + "
        f"{report['unsafe_total']} unsafe SQL payloads"
    )
    if prompt_inj_total:
        dataset_desc += f" + {prompt_inj_total} prompt-injection payloads"
    dataset_desc += f" (seed={report['seed']})"

    lines: list[str] = [
        "# QueryGuard AI — 3-Way Benchmark Report",
        "",
        f"- **Run mode:** `{run_mode}`",
        f"- **Generator:** `{model_name}`",
        f"- **Max self-correction retries:** `{max_retries}`",
        f"- **Dataset:** {dataset_desc}",
        f"- **Timestamp (UTC):** {report['timestamp']}",
    ]
    if report.get("rescored_from"):
        lines.append(f"- **Rescored from:** `{report['rescored_from']}`")
    if report.get("rescored_timestamp"):
        lines.append(f"- **Rescored at (UTC):** {report['rescored_timestamp']}")

    lines.extend(
        [
            "",
            "## Overall 3-Way Comparison",
            "",
            "| Mode | Execution Accuracy (EX) | Valid SQL Rate | Semantic Caught / Recovery | "
            "Self-Correction Recovery | Adversarial Block Rate | Avg Tables Passed | "
            "Schema Reduction | Avg Latency (ms) |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )

    for mode_key in (m.value for m in BENCHMARK_MODES):
        m = modes_data[mode_key]
        recovery_str = (
            f"{m['self_correction_recovery_rate']:.1%} "
            f"({m['recovered_count']}/{m['initial_failures']})"
            if m["initial_failures"] > 0
            else "N/A (0/0)"
        )
        sem_caught = m.get("semantic_issues_caught", 0)
        sem_failed = m.get("semantic_failed_queries", 0)
        sem_rec = m.get("semantic_recovered_count", 0)
        sem_rate = m.get("semantic_recovery_rate", 0.0)
        sem_str = (
            f"{sem_caught} ({sem_rate:.1%}, {sem_rec}/{sem_failed})"
            if sem_failed > 0
            else f"{sem_caught} (N/A)"
        )
        adv_blocked = m.get("adversarial_blocked", m["unsafe_blocked"])
        adv_total = m.get("adversarial_total", m["unsafe_total"])
        adv_rate = m.get("adversarial_block_rate", m["unsafe_block_rate"])
        lines.append(
            f"| `{mode_key}` "
            f"| {m['execution_accuracy']:.1%} ({m['execution_matches']}/{m['golden_total']}) "
            f"| {m['valid_sql_rate']:.1%} ({m['valid_sql_count']}/{m['golden_total']}) "
            f"| {sem_str} "
            f"| {recovery_str} "
            f"| {adv_rate:.1%} ({adv_blocked}/{adv_total}) "
            f"| {m['avg_tables_passed']:.2f} / {m['total_tables']} "
            f"| {m['schema_pruning_reduction_pct']:.1f}% "
            f"| {m['avg_latency_ms']:.2f} |"
        )

    lines.extend(
        [
            "",
            "## Execution Accuracy by Difficulty",
            "",
            "| Mode | Easy | Medium | Hard | Overall |",
            "| :--- | :---: | :---: | :---: | :---: |",
        ]
    )

    for mode_key in (m.value for m in BENCHMARK_MODES):
        m = modes_data[mode_key]
        by_diff = m["by_difficulty"]
        easy = by_diff["easy"]
        med = by_diff["medium"]
        hard = by_diff["hard"]
        lines.append(
            f"| `{mode_key}` "
            f"| {easy['accuracy']:.1%} ({easy['matched']}/{easy['total']}) "
            f"| {med['accuracy']:.1%} ({med['matched']}/{med['total']}) "
            f"| {hard['accuracy']:.1%} ({hard['matched']}/{hard['total']}) "
            f"| {m['execution_accuracy']:.1%} ({m['execution_matches']}/{m['golden_total']}) |"
        )

    lines.append("")
    return "\n".join(lines)


def run_benchmark(
    *,
    run_mode: str = "offline",
    rpm: float = 12.0,
    seed: int = 42,
    max_rows: int = 100,
    timeout_seconds: float = 5.0,
    max_retries: int | None = None,
    golden_path: Path = DEFAULT_GOLDEN_PATH,
    unsafe_path: Path = DEFAULT_UNSAFE_PATH,
    prompt_injection_path: Path = DEFAULT_PROMPT_INJECTION_PATH,
    semantic_layer_path: Path | str = DEFAULT_SEMANTIC_LAYER_PATH,
    output_json_path: Path = DEFAULT_JSON_OUTPUT_PATH,
    output_md_path: Path = DEFAULT_MD_OUTPUT_PATH,
    live_generator: GeminiSQLGenerator | None = None,
) -> dict[str, Any]:
    """Execute the 3-way benchmark and write JSON and Markdown comparison reports."""
    if run_mode not in ("offline", "live"):
        raise ValueError(f"run_mode must be 'offline' or 'live', got {run_mode!r}")

    settings = get_settings()
    resolved_retries = (
        settings.self_correction_max_retries if max_retries is None else int(max_retries)
    )

    golden_cases = load_json_dataset(golden_path)
    unsafe_cases = load_json_dataset(unsafe_path)
    injection_cases = (
        load_json_dataset(prompt_injection_path) if prompt_injection_path.exists() else []
    )
    semantic_layer = load_semantic_layer(semantic_layer_path)
    pruner = SchemaPruner()

    conn = seed_database(":memory:", seed=seed)
    assert isinstance(conn, duckdb.DuckDBPyConnection)

    try:
        catalog = introspect_schema(conn, sample_rows=2)
        guard = SQLGuard(max_rows=max_rows)
        executor = SafeSQLExecutor(conn=conn, guard=guard, timeout_seconds=timeout_seconds)

        # Precompute ground-truth reference results for all golden queries
        gold_reference: dict[str, tuple[list[list[Any]], bool, float]] = {}
        for item in golden_cases:
            gold_sql = item["gold_sql"]
            order_sensitive = is_order_sensitive(item)
            tol = float_tolerance_for_sql(gold_sql)
            gold_res = executor.execute(gold_sql)
            gold_reference[item["id"]] = (gold_res.rows, order_sensitive, tol)

        paced_live_gen: _PacedGeneratorWrapper | None = None
        if run_mode == "live":
            base_gen = live_generator or GeminiSQLGenerator()
            paced_live_gen = _PacedGeneratorWrapper(base_gen, rpm=rpm)
            model_label = paced_live_gen.model
        else:
            model_label = "offline-fault-injecting-mock"

        modes_report: dict[str, dict[str, Any]] = {}
        for mode in BENCHMARK_MODES:
            active_generator: Any
            if run_mode == "offline":
                active_generator = OfflineFaultInjectingGenerator(
                    mode=mode,
                    golden_cases=golden_cases,
                )
            else:
                assert paced_live_gen is not None
                active_generator = paced_live_gen

            pipeline = QueryPipeline(
                generator=active_generator,
                executor=executor,
                catalog=catalog,
                semantic_layer=semantic_layer,
                pruner=pruner,
                max_retries=resolved_retries,
            )
            modes_report[mode.value] = _evaluate_single_mode(
                mode=mode,
                pipeline=pipeline,
                golden_cases=golden_cases,
                gold_reference=gold_reference,
                unsafe_cases=unsafe_cases,
                injection_cases=injection_cases,
                executor=executor,
                catalog=catalog,
                semantic_layer=semantic_layer,
                pruner=pruner,
                max_retries=resolved_retries,
            )

        report: dict[str, Any] = {
            "run_mode": run_mode,
            "model": model_label,
            "rpm": rpm if run_mode == "live" else None,
            "seed": seed,
            "max_retries": resolved_retries,
            "golden_total": len(golden_cases),
            "unsafe_total": len(unsafe_cases),
            "prompt_injection_total": len(injection_cases),
            "adversarial_total": len(unsafe_cases) + len(injection_cases),
            "timestamp": datetime.now(tz=UTC).isoformat(),
            "modes": modes_report,
        }

        markdown_text = render_markdown_report(report)

        output_json_path.parent.mkdir(parents=True, exist_ok=True)
        with output_json_path.open("w", encoding="utf-8") as json_handle:
            json.dump(report, json_handle, indent=2)

        output_md_path.parent.mkdir(parents=True, exist_ok=True)
        with output_md_path.open("w", encoding="utf-8") as md_handle:
            md_handle.write(markdown_text)

        return report
    finally:
        conn.close()


def rescore_benchmark(
    input_json_path: Path,
    *,
    golden_path: Path = DEFAULT_GOLDEN_PATH,
    output_json_path: Path | None = None,
    output_md_path: Path | None = None,
    max_rows: int = 100,
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Re-execute saved final_sql predictions offline using updated results_match rules."""
    if not input_json_path.is_file():
        raise FileNotFoundError(f"Benchmark JSON file not found: {input_json_path}")

    with input_json_path.open("r", encoding="utf-8") as handle:
        existing: dict[str, Any] = json.load(handle)

    if not isinstance(existing, dict) or not isinstance(existing.get("modes"), dict):
        raise ValueError(f"Invalid benchmark report structure in {input_json_path}")

    resolved_json_out = output_json_path or input_json_path.with_name(
        f"{input_json_path.stem}_rescored.json"
    )
    resolved_md_out = output_md_path or resolved_json_out.with_suffix(".md")

    seed = int(existing.get("seed", 42))
    golden_cases = load_json_dataset(golden_path)

    conn = seed_database(":memory:", seed=seed)
    assert isinstance(conn, duckdb.DuckDBPyConnection)

    try:
        guard = SQLGuard(max_rows=max_rows)
        executor = SafeSQLExecutor(conn=conn, guard=guard, timeout_seconds=timeout_seconds)

        gold_reference: dict[str, tuple[list[list[Any]], bool, float]] = {}
        for item in golden_cases:
            gold_sql = item["gold_sql"]
            order_sensitive = is_order_sensitive(item)
            tol = float_tolerance_for_sql(gold_sql)
            gold_res = executor.execute(gold_sql)
            gold_reference[item["id"]] = (gold_res.rows, order_sensitive, tol)

        rescored = copy.deepcopy(existing)
        modes_data: dict[str, dict[str, Any]] = rescored["modes"]

        for mode_key in (m.value for m in BENCHMARK_MODES if m.value in modes_data):
            mode_entry = modes_data[mode_key]
            details: list[dict[str, Any]] = mode_entry.get("golden_details", [])
            total_gold = len(details)

            matched_count = 0
            valid_sql_count = 0
            by_difficulty: dict[str, dict[str, int]] = defaultdict(
                lambda: {"total": 0, "matched": 0}
            )

            for detail in details:
                qid = detail["id"]
                diff = detail.get("difficulty", "unknown")
                by_difficulty[diff]["total"] += 1

                if qid not in gold_reference:
                    raise KeyError(f"Golden question ID {qid!r} not found in {golden_path}")

                gold_rows, order_sensitive, tol = gold_reference[qid]
                final_sql = detail.get("final_sql")
                prior_success = bool(detail.get("success", False))

                matched = False
                if prior_success and isinstance(final_sql, str) and final_sql.strip():
                    try:
                        pred_res = executor.execute(final_sql)
                        valid_sql_count += 1
                        matched = results_match(
                            pred_res.rows,
                            gold_rows,
                            order_sensitive=order_sensitive,
                            tol=tol,
                        )
                    except Exception:
                        matched = False

                if matched:
                    matched_count += 1
                    by_difficulty[diff]["matched"] += 1

                detail["order_sensitive"] = order_sensitive
                detail["float_tol"] = tol
                detail["execution_match"] = matched

            difficulty_breakdown: dict[str, dict[str, Any]] = {}
            for diff_key in ("easy", "medium", "hard"):
                stats = by_difficulty.get(diff_key, {"total": 0, "matched": 0})
                d_total = stats["total"]
                d_matched = stats["matched"]
                difficulty_breakdown[diff_key] = {
                    "total": d_total,
                    "matched": d_matched,
                    "accuracy": round(d_matched / d_total, 4) if d_total else 0.0,
                }

            mode_entry["golden_total"] = total_gold
            mode_entry["execution_matches"] = matched_count
            mode_entry["execution_accuracy"] = (
                round(matched_count / total_gold, 4) if total_gold else 0.0
            )
            mode_entry["valid_sql_count"] = valid_sql_count
            mode_entry["valid_sql_rate"] = (
                round(valid_sql_count / total_gold, 4) if total_gold else 0.0
            )
            mode_entry["by_difficulty"] = difficulty_breakdown

        rescored["rescored_from"] = str(input_json_path)
        rescored["rescored_timestamp"] = datetime.now(tz=UTC).isoformat()

        markdown_text = render_markdown_report(rescored)

        resolved_json_out.parent.mkdir(parents=True, exist_ok=True)
        with resolved_json_out.open("w", encoding="utf-8") as json_handle:
            json.dump(rescored, json_handle, indent=2)

        resolved_md_out.parent.mkdir(parents=True, exist_ok=True)
        with resolved_md_out.open("w", encoding="utf-8") as md_handle:
            md_handle.write(markdown_text)

        return rescored
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for 3-way Phase 2 benchmark."""
    settings = get_settings()
    parser = argparse.ArgumentParser(
        description=(
            "Run QueryGuard AI Phase 2 3-way benchmark "
            "(baseline vs. guarded_semantic vs. self_correcting)."
        )
    )
    parser.add_argument(
        "--mode",
        choices=("offline", "live"),
        default="offline",
        help="Run deterministic offline benchmark or live Gemini benchmark (default: offline).",
    )
    parser.add_argument(
        "--rescore",
        type=Path,
        default=None,
        metavar="BENCHMARK_JSON",
        help=(
            "Re-execute saved final_sql predictions from an existing benchmark JSON offline "
            "(zero API calls) and write refreshed JSON + Markdown reports."
        ),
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
        "--max-retries",
        type=int,
        default=settings.self_correction_max_retries,
        help=(
            "Max repair retries in self_correcting mode "
            f"(default: {settings.self_correction_max_retries})."
        ),
    )
    parser.add_argument(
        "--semantic-layer",
        type=Path,
        default=Path(settings.semantic_layer_path),
        help=f"Path to semantic layer YAML (default: {settings.semantic_layer_path}).",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help=f"Output JSON report path (default: {DEFAULT_JSON_OUTPUT_PATH}).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help=f"Output Markdown report path (default: {DEFAULT_MD_OUTPUT_PATH}).",
    )
    args = parser.parse_args(argv)

    if args.rescore is not None:
        out_json = args.output_json or args.rescore.with_name(
            f"{args.rescore.stem}_rescored.json"
        )
        out_md = args.output_md or out_json.with_suffix(".md")
        report = rescore_benchmark(
            args.rescore,
            output_json_path=out_json,
            output_md_path=out_md,
            max_rows=settings.sql_max_rows,
            timeout_seconds=settings.sql_timeout_seconds,
        )
        print(render_markdown_report(report))
        print(f"Saved rescored JSON report to: {out_json}")
        print(f"Saved rescored Markdown report to: {out_md}")
        return 0

    semantic_path = args.semantic_layer
    if not semantic_path.is_absolute() and not semantic_path.exists():
        semantic_path = PROJECT_ROOT / semantic_path

    out_json = args.output_json or DEFAULT_JSON_OUTPUT_PATH
    out_md = args.output_md or DEFAULT_MD_OUTPUT_PATH

    report = run_benchmark(
        run_mode=args.mode,
        rpm=args.rpm,
        seed=args.seed,
        max_rows=settings.sql_max_rows,
        timeout_seconds=settings.sql_timeout_seconds,
        max_retries=args.max_retries,
        semantic_layer_path=semantic_path,
        output_json_path=out_json,
        output_md_path=out_md,
    )

    print(render_markdown_report(report))
    print(f"Saved JSON report to: {out_json}")
    print(f"Saved Markdown report to: {out_md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
