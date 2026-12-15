"""Offline tests for the YAML business-metric semantic layer and loader."""

from __future__ import annotations

from pathlib import Path

import pytest

from queryguard.semantic.layer import (
    JoinRelationship,
    MetricDefinition,
    SemanticLayer,
    load_semantic_layer,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SEMANTIC_YAML_PATH = PROJECT_ROOT / "config" / "semantic_layer.yaml"

EXPECTED_METRICS = {
    "mrr",
    "arr",
    "churn_rate",
    "net_revenue",
    "gross_revenue",
    "gross_margin",
    "aov",
    "refund_rate",
    "avg_csat",
    "avg_resolution_hours",
}

EXPECTED_JOINS = {
    ("subscriptions", "customer_id", "customers", "customer_id"),
    ("orders", "customer_id", "customers", "customer_id"),
    ("orders", "product_id", "products", "product_id"),
    ("support_tickets", "customer_id", "customers", "customer_id"),
}


def test_load_semantic_layer_contains_all_required_metrics_and_joins() -> None:
    layer = load_semantic_layer(SEMANTIC_YAML_PATH)

    assert isinstance(layer, SemanticLayer)
    assert set(layer.metric_names()) == EXPECTED_METRICS

    for metric_name in EXPECTED_METRICS:
        metric = layer.get_metric(metric_name)
        assert metric is not None
        assert isinstance(metric, MetricDefinition)
        assert metric.display_name
        assert metric.description
        assert metric.sql_formula
        assert len(metric.tables) >= 1
        assert len(metric.synonyms) >= 1

    # Verify key canonical formulas and filters
    mrr = layer.get_metric("mrr")
    assert mrr is not None
    assert "mrr_usd" in mrr.sql_formula
    assert any("active" in flt for flt in mrr.filters)

    arr = layer.get_metric("arr")
    assert arr is not None
    assert "12" in arr.sql_formula
    assert any("active" in flt for flt in arr.filters)

    net_rev = layer.get_metric("net_revenue")
    assert net_rev is not None
    assert "net_amount" in net_rev.sql_formula
    assert any("completed" in flt for flt in net_rev.filters)

    gross_margin = layer.get_metric("gross_margin")
    assert gross_margin is not None
    assert set(gross_margin.tables) == {"orders", "products"}
    assert "cost_price" in gross_margin.sql_formula

    avg_csat = layer.get_metric("avg_csat")
    assert avg_csat is not None
    assert avg_csat.filters == []
    assert "ignores null" in avg_csat.description.lower()

    # Verify v2.0 table_roles cardinality metadata
    assert layer.fact_tables() == {"orders", "subscriptions", "support_tickets"}
    assert layer.dimension_tables() == {"customers", "products"}

    # Verify canonical joins
    actual_joins = {
        (j.left_table, j.left_column, j.right_table, j.right_column) for j in layer.joins
    }
    assert EXPECTED_JOINS.issubset(actual_joins)
    assert all(isinstance(j, JoinRelationship) for j in layer.joins)


def test_joins_for_tables_filters_to_present_tables_and_renders_prompt() -> None:
    layer = load_semantic_layer(SEMANTIC_YAML_PATH)

    joins = layer.joins_for_tables(["orders", "products"])
    assert len(joins) == 1
    assert joins[0].condition == "orders.product_id = products.product_id"

    prompt = layer.to_prompt_text()
    assert "### Business Metric Definitions" in prompt
    assert "### Canonical Join Relationships" in prompt
    assert "orders.product_id = products.product_id" in prompt


def test_load_semantic_layer_error_handling(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_semantic_layer(tmp_path / "does_not_exist.yaml")

    invalid_file = tmp_path / "empty.yaml"
    invalid_file.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="YAML mapping"):
        load_semantic_layer(invalid_file)
