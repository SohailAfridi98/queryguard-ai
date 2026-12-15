"""Offline tests for deterministic AST SemanticValidator."""

from __future__ import annotations

from pathlib import Path

from evals.run_eval import DEFAULT_GOLDEN_PATH, load_json_dataset
from queryguard.semantic.layer import load_semantic_layer
from queryguard.semantic.validator import SemanticValidator

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SEMANTIC_YAML_PATH = PROJECT_ROOT / "config" / "semantic_layer.yaml"


def test_all_25_golden_queries_pass_with_zero_false_positives() -> None:
    layer = load_semantic_layer(SEMANTIC_YAML_PATH)
    validator = SemanticValidator(layer)
    golden = load_json_dataset(DEFAULT_GOLDEN_PATH)

    assert len(golden) == 25
    for item in golden:
        res = validator.validate(item["gold_sql"])
        assert res.valid is True, (
            f"False positive semantic error on {item['id']}: "
            f"{[(i.code, i.message) for i in res.errors]}"
        )
        assert res.errors == []


def test_join_fanout_catches_live_q21_and_q24_and_passes_cte_fixes() -> None:
    layer = load_semantic_layer(SEMANTIC_YAML_PATH)
    validator = SemanticValidator(layer)

    # Exact live q21 fan-out pattern (direct join of subscriptions + support_tickets)
    q21_fanout = (
        "SELECT c.segment, COUNT(t.ticket_id) AS total_tickets, AVG(t.csat_score) AS avg_csat "
        "FROM customers AS c "
        "INNER JOIN subscriptions AS s ON c.customer_id = s.customer_id "
        "LEFT JOIN support_tickets AS t ON c.customer_id = t.customer_id "
        "WHERE s.status = 'active' "
        "GROUP BY c.segment"
    )
    res_q21 = validator.validate(q21_fanout)
    assert res_q21.valid is False
    assert any(i.code == "JOIN_FANOUT" and i.severity == "error" for i in res_q21.issues)

    # Exact live q24 fan-out pattern (SUM over churned subscriptions + support_tickets join)
    q24_fanout = (
        "SELECT c.company_name, "
        "SUM(CASE WHEN s.status = 'churned' THEN s.mrr_usd ELSE 0 END) AS total_churned_mrr, "
        "COUNT(DISTINCT CASE WHEN t.priority IN ('High', 'Critical') THEN t.ticket_id END) "
        "AS high_critical_ticket_count "
        "FROM customers AS c "
        "JOIN subscriptions AS s ON c.customer_id = s.customer_id "
        "JOIN support_tickets AS t ON c.customer_id = t.customer_id "
        "WHERE s.status = 'churned' AND t.priority IN ('High', 'Critical') "
        "GROUP BY c.customer_id, c.company_name"
    )
    res_q24 = validator.validate(q24_fanout)
    assert res_q24.valid is False
    assert any(i.code == "JOIN_FANOUT" and i.severity == "error" for i in res_q24.issues)

    # CTE-pre-aggregated fixes pass cleanly
    golden_by_id = {item["id"]: item["gold_sql"] for item in load_json_dataset(DEFAULT_GOLDEN_PATH)}
    assert validator.validate(golden_by_id["q21"]).valid is True
    assert validator.validate(golden_by_id["q24"]).valid is True


def test_metric_filter_leak_catches_live_q12_and_passes_fixed_sql() -> None:
    layer = load_semantic_layer(SEMANTIC_YAML_PATH)
    validator = SemanticValidator(layer)

    q12_leaky = (
        "SELECT priority, AVG(csat_score) AS avg_csat, "
        "AVG(resolution_hours) AS avg_resolution_hours "
        "FROM support_tickets "
        "WHERE csat_score IS NOT NULL "
        "GROUP BY priority"
    )
    res = validator.validate(q12_leaky)
    assert res.valid is False
    assert any(i.code == "METRIC_FILTER_LEAK" and i.severity == "error" for i in res.issues)

    # Also catches canonicalized `WHERE NOT csat_score IS NULL`
    q12_leaky_not = (
        "SELECT priority, AVG(csat_score) AS avg_csat, "
        "AVG(resolution_hours) AS avg_resolution_hours "
        "FROM support_tickets "
        "WHERE NOT csat_score IS NULL "
        "GROUP BY priority"
    )
    assert validator.validate(q12_leaky_not).valid is False

    # Fixed SQL without global WHERE csat_score IS NOT NULL passes
    q12_fixed = (
        "SELECT priority, AVG(csat_score) AS avg_csat, "
        "AVG(resolution_hours) AS avg_resolution_hours "
        "FROM support_tickets GROUP BY priority"
    )
    assert validator.validate(q12_fixed).valid is True


def test_undeclared_join_and_missing_metric_filter_warning() -> None:
    layer = load_semantic_layer(SEMANTIC_YAML_PATH)
    validator = SemanticValidator(layer)

    bad_join = (
        "SELECT c.company_name, SUM(o.net_amount) "
        "FROM orders o JOIN customers c ON o.order_id = c.customer_id "
        "GROUP BY c.company_name"
    )
    res_join = validator.validate(bad_join)
    assert res_join.valid is False
    assert any(i.code == "UNDECLARED_JOIN" and i.severity == "error" for i in res_join.issues)

    # Missing status filter for MRR emits a warning only (still valid=True)
    missing_status = "SELECT SUM(mrr_usd) AS total_mrr FROM subscriptions"
    res_warn = validator.validate(missing_status, matched_metrics=["mrr"])
    assert res_warn.valid is True
    assert any(
        i.code == "MISSING_METRIC_FILTER" and i.severity == "warning"
        for i in res_warn.issues
    )

    # With status referenced, no warning
    with_status = "SELECT SUM(mrr_usd) AS total_mrr FROM subscriptions WHERE status = 'active'"
    res_clean = validator.validate(with_status, matched_metrics=["mrr"])
    assert res_clean.valid is True
    assert res_clean.warnings == []
