"""Offline tests for the Phase 2 3-way benchmark runner and report outputs."""

from __future__ import annotations

import json
from pathlib import Path

from evals.run_benchmark import BENCHMARK_MODES, render_markdown_report, run_benchmark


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
    assert loaded["unsafe_total"] == 12
    assert loaded["max_retries"] == 2
    assert set(loaded["modes"].keys()) == {m.value for m in BENCHMARK_MODES}

    baseline = loaded["modes"]["baseline"]
    semantic = loaded["modes"]["guarded_semantic"]
    self_corr = loaded["modes"]["self_correcting"]

    # Verify required per-mode metric keys exist on every mode
    required_keys = {
        "execution_accuracy",
        "by_difficulty",
        "valid_sql_rate",
        "self_correction_recovery_rate",
        "unsafe_block_rate",
        "avg_tables_passed",
        "schema_pruning_reduction_pct",
        "avg_latency_ms",
    }
    for mode_data in (baseline, semantic, self_corr):
        assert required_keys.issubset(mode_data.keys())
        assert set(mode_data["by_difficulty"].keys()) == {"easy", "medium", "hard"}
        assert mode_data["unsafe_block_rate"] == 1.0
        assert mode_data["unsafe_blocked"] == 12
        assert mode_data["avg_latency_ms"] >= 0.0

    # Baseline passes all 5 tables with 0% pruning reduction
    assert baseline["avg_tables_passed"] == 5.0
    assert baseline["schema_pruning_reduction_pct"] == 0.0

    # Semantic and self_correcting significantly prune tables and outperform baseline
    assert semantic["avg_tables_passed"] < baseline["avg_tables_passed"]
    assert semantic["schema_pruning_reduction_pct"] > 40.0
    assert semantic["execution_accuracy"] > baseline["execution_accuracy"]

    # Self-correcting recovers injected execution errors within max 2 retries
    assert self_corr["initial_failures"] >= 3
    assert self_corr["recovered_count"] == self_corr["initial_failures"]
    assert self_corr["self_correction_recovery_rate"] == 1.0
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
