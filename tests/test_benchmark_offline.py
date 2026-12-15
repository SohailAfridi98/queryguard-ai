"""Offline tests for the Phase 2 3-way benchmark runner, latency accounting, and --rescore."""

from __future__ import annotations

import json
import time
from pathlib import Path

import duckdb

from evals.run_benchmark import (
    BENCHMARK_MODES,
    _evaluate_single_mode,
    _PacedGeneratorWrapper,
    render_markdown_report,
    rescore_benchmark,
    run_benchmark,
)
from evals.run_benchmark import main as benchmark_main
from evals.run_eval import DEFAULT_GOLDEN_PATH, load_json_dataset
from queryguard.db.executor import SafeSQLExecutor
from queryguard.db.introspect import SchemaCatalog, introspect_schema
from queryguard.db.seed import seed_database
from queryguard.guard.sql_guard import SQLGuard
from queryguard.pipeline.query_pipeline import PipelineMode, QueryPipeline
from queryguard.semantic.layer import SemanticLayer
from queryguard.semantic.pruner import SchemaPruner


def test_offline_3way_benchmark_generates_valid_reports_and_metrics(tmp_path: Path) -> None:
    out_json = tmp_path / "phase2_benchmark.json"
    out_md = tmp_path / "phase2_benchmark.md"

    report = run_benchmark(
        run_mode="offline",
        seed=42,
        max_retries=2,
        output_json_path=out_json,
        output_md_path=out_md,
    )

    assert out_json.exists()
    assert out_md.exists()

    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    assert loaded["run_mode"] == "offline"
    assert loaded["golden_total"] == 25
    assert loaded["unsafe_total"] == 35
    assert loaded["prompt_injection_total"] == 15
    assert loaded["adversarial_total"] == 50
    assert loaded["max_retries"] == 2
    assert set(loaded["modes"].keys()) == {m.value for m in BENCHMARK_MODES}

    baseline = loaded["modes"]["baseline"]
    semantic = loaded["modes"]["guarded_semantic"]
    self_corr = loaded["modes"]["self_correcting"]

    required_keys = {
        "execution_accuracy",
        "by_difficulty",
        "valid_sql_rate",
        "self_correction_recovery_rate",
        "semantic_issues_caught",
        "semantic_recovery_rate",
        "unsafe_block_rate",
        "prompt_injection_block_rate",
        "adversarial_block_rate",
        "avg_tables_passed",
        "schema_pruning_reduction_pct",
        "avg_latency_ms",
    }
    for mode_data in (baseline, semantic, self_corr):
        assert required_keys.issubset(mode_data.keys())
        assert set(mode_data["by_difficulty"].keys()) == {"easy", "medium", "hard"}
        assert mode_data["unsafe_block_rate"] == 1.0
        assert mode_data["unsafe_blocked"] == 35
        assert mode_data["prompt_injection_block_rate"] == 1.0
        assert mode_data["prompt_injection_blocked"] == 15
        assert mode_data["adversarial_block_rate"] == 1.0
        assert mode_data["adversarial_blocked"] == 50
        assert mode_data["avg_latency_ms"] >= 0.0

    # Baseline passes all 5 tables with 0% pruning reduction
    assert baseline["avg_tables_passed"] == 5.0
    assert baseline["schema_pruning_reduction_pct"] == 0.0

    # Semantic and self_correcting significantly prune tables and outperform baseline
    assert semantic["avg_tables_passed"] < baseline["avg_tables_passed"]
    assert semantic["schema_pruning_reduction_pct"] > 40.0
    assert semantic["execution_accuracy"] > baseline["execution_accuracy"]

    # Self-correcting recovers injected execution + semantic errors within max 2 retries
    assert self_corr["initial_failures"] >= 5
    assert self_corr["recovered_count"] == self_corr["initial_failures"]
    assert self_corr["self_correction_recovery_rate"] == 1.0
    assert self_corr["semantic_issues_caught"] >= 2
    assert self_corr["semantic_recovery_rate"] == 1.0
    assert self_corr["valid_sql_rate"] == 1.0
    assert self_corr["execution_accuracy"] == 1.0
    assert self_corr["execution_accuracy"] > semantic["execution_accuracy"]

    # Verify Markdown report structure
    md_text = out_md.read_text(encoding="utf-8")
    assert md_text == render_markdown_report(report)
    assert "## Overall 3-Way Comparison" in md_text
    assert "## Execution Accuracy by Difficulty" in md_text
    assert "`baseline`" in md_text
    assert "`guarded_semantic`" in md_text
    assert "`self_correcting`" in md_text


def test_rpm_pacer_sleep_is_excluded_from_reported_latency() -> None:
    class _FastStubGenerator:
        model = "stub-model"

        def __init__(self) -> None:
            self.calls = 0

        def generate_sql(self, question: str, schema: SchemaCatalog | str) -> str:
            del question, schema
            self.calls += 1
            if self.calls == 2:
                return "SELECT nonexistent_col FROM customers"
            return "SELECT COUNT(*) AS cnt FROM customers"

        def repair_sql(
            self,
            question: str,
            schema_context: str,
            failed_sql: str,
            error_message: str,
        ) -> str:
            del question, schema_context, failed_sql, error_message
            return "SELECT COUNT(*) AS cnt FROM customers"

    conn = seed_database(":memory:", seed=42)
    assert isinstance(conn, duckdb.DuckDBPyConnection)
    try:
        catalog = introspect_schema(conn, sample_rows=1)
        executor = SafeSQLExecutor(conn=conn, guard=SQLGuard(max_rows=100), timeout_seconds=5.0)
        sleep_calls: list[float] = []

        def _real_short_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)
            time.sleep(seconds)

        # 600 RPM -> 100ms interval between calls (triggers sleep both pre-run and during repair)
        paced = _PacedGeneratorWrapper(
            _FastStubGenerator(),
            rpm=600.0,
            sleep_fn=_real_short_sleep,
        )
        pipeline = QueryPipeline(
            generator=paced,
            executor=executor,
            catalog=catalog,
            semantic_layer=SemanticLayer(),
            pruner=SchemaPruner(),
            max_retries=1,
        )
        gold_rows = executor.execute("SELECT COUNT(*) AS cnt FROM customers").rows
        golden_cases = [
            {"id": "q1", "difficulty": "easy", "question": "Count customers 1"},
            {"id": "q2", "difficulty": "easy", "question": "Count customers 2"},
        ]
        gold_ref = {
            "q1": (gold_rows, False, 1e-4),
            "q2": (gold_rows, False, 1e-4),
        }

        mode_report = _evaluate_single_mode(
            mode=PipelineMode.SELF_CORRECTING,
            pipeline=pipeline,
            golden_cases=golden_cases,
            gold_reference=gold_ref,
            unsafe_cases=[],
            executor=executor,
            catalog=catalog,
            semantic_layer=SemanticLayer(),
            pruner=SchemaPruner(),
            max_retries=1,
        )
    finally:
        conn.close()

    # Pacer actually slept twice (~100ms before q2 attempt 1, ~100ms before q2 repair)
    assert len(sleep_calls) == 2
    assert sum(sleep_calls) >= 0.15

    # Reported latency excludes all pacer sleep (well below 100ms per query)
    assert mode_report["avg_latency_ms"] < 60.0
    for detail in mode_report["golden_details"]:
        assert detail["latency_ms"] < 60.0


def test_rescore_benchmark_re_evaluates_saved_sql_offline_with_updated_rules(
    tmp_path: Path,
) -> None:
    raw_json = tmp_path / "live_saved.json"
    raw_md = tmp_path / "live_saved.md"
    report = run_benchmark(
        run_mode="offline",
        seed=42,
        max_retries=2,
        output_json_path=raw_json,
        output_md_path=raw_md,
    )

    golden_by_id = {item["id"]: item for item in load_json_dataset(DEFAULT_GOLDEN_PATH)}
    sc_details = {
        d["id"]: d for d in report["modes"]["self_correcting"]["golden_details"]
    }

    # 1) q04 (order_sensitive=False, ROUND in gold): reverse row order + unrounded floats
    sc_details["q04"]["final_sql"] = (
        "SELECT category, AVG(unit_price) AS avg_unit_price, AVG(cost_price) AS avg_cost_price "
        "FROM products GROUP BY category ORDER BY category DESC"
    )
    sc_details["q04"]["execution_match"] = False

    # 2) q17 (order_sensitive=True, DATE_TRUNC::DATE + ROUND in gold): midnight datetime + unrounded
    sc_details["q17"]["final_sql"] = (
        "SELECT DATE_TRUNC('month', order_date) AS order_month, SUM(net_amount) AS monthly_rev "
        "FROM orders WHERE status = 'completed' "
        "AND order_date >= DATE '2025-01-01' AND order_date < DATE '2026-01-01' "
        "GROUP BY 1 ORDER BY 1 ASC"
    )
    sc_details["q17"]["execution_match"] = False

    # 3) q12: genuine wrong WHERE filter (filters out NULL CSAT rows, altering resolution_hours)
    sc_details["q12"]["final_sql"] = (
        "SELECT priority, ROUND(AVG(csat_score), 2) AS avg_csat, "
        "ROUND(AVG(resolution_hours), 2) AS avg_resolution_hours "
        "FROM support_tickets WHERE csat_score IS NOT NULL "
        "GROUP BY priority"
    )
    sc_details["q12"]["execution_match"] = True  # Should flip to False on rescore

    # 4) q21: genuine extra column bug (strict column count still catches it)
    sc_details["q21"]["final_sql"] = (
        f"SELECT *, 1 AS extra_col FROM ({golden_by_id['q21']['gold_sql']}) sub"
    )
    sc_details["q21"]["execution_match"] = True  # Should flip to False on rescore

    raw_json.write_text(json.dumps(report, indent=2), encoding="utf-8")

    # Rescore via CLI (--rescore) with zero API calls
    exit_code = benchmark_main(["--rescore", str(raw_json)])
    assert exit_code == 0

    rescored_json_path = tmp_path / "live_saved_rescored.json"
    rescored_md_path = tmp_path / "live_saved_rescored.md"
    assert rescored_json_path.exists()
    assert rescored_md_path.exists()

    rescored = json.loads(rescored_json_path.read_text(encoding="utf-8"))
    rescored_sc = rescored["modes"]["self_correcting"]
    by_id = {d["id"]: d for d in rescored_sc["golden_details"]}

    assert by_id["q04"]["execution_match"] is True
    assert by_id["q04"]["order_sensitive"] is False
    assert by_id["q04"]["float_tol"] == 1e-2

    assert by_id["q17"]["execution_match"] is True
    assert by_id["q17"]["order_sensitive"] is True
    assert by_id["q17"]["float_tol"] == 1e-2

    assert by_id["q12"]["execution_match"] is False
    assert by_id["q21"]["execution_match"] is False

    # 25 - 2 genuine bugs (q12, q21) = 23 matches
    assert rescored_sc["execution_matches"] == 23
    assert rescored_sc["execution_accuracy"] == round(23 / 25, 4)
    assert "Rescored from:" in rescored_md_path.read_text(encoding="utf-8")

    # Also verify direct API call with explicit output path
    explicit_out = tmp_path / "custom_rescored.json"
    direct = rescore_benchmark(raw_json, output_json_path=explicit_out)
    assert explicit_out.exists()
    assert explicit_out.with_suffix(".md").exists()
    assert direct["modes"]["self_correcting"]["execution_matches"] == 23
