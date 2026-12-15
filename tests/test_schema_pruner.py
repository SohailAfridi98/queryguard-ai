"""Offline tests for deterministic SchemaPruner and PrunedContext."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from queryguard.db.introspect import SchemaCatalog, introspect_schema
from queryguard.db.seed import seed_database
from queryguard.semantic.layer import SemanticLayer, load_semantic_layer
from queryguard.semantic.pruner import SchemaPruner

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SEMANTIC_YAML_PATH = PROJECT_ROOT / "config" / "semantic_layer.yaml"


@pytest.fixture(scope="module")
def catalog_and_semantic() -> tuple[SchemaCatalog, SemanticLayer]:
    conn = seed_database(":memory:", seed=42)
    assert isinstance(conn, duckdb.DuckDBPyConnection)
    try:
        catalog = introspect_schema(conn, sample_rows=2)
    finally:
        conn.close()
    semantic_layer = load_semantic_layer(SEMANTIC_YAML_PATH)
    return catalog, semantic_layer


def test_single_domain_query_prunes_unrelated_tables(
    catalog_and_semantic: tuple[SchemaCatalog, SemanticLayer],
) -> None:
    catalog, semantic = catalog_and_semantic
    pruner = SchemaPruner()

    ctx = pruner.prune(
        "What is the total active MRR across all subscriptions?",
        catalog=catalog,
        semantic_layer=semantic,
    )

    assert ctx.fallback_used is False
    assert ctx.selected_table_names == ["subscriptions"]
    assert ctx.total_tables == 5
    assert ctx.reduction_pct == 80.0
    assert "mrr" in ctx.matched_metric_names

    prompt = ctx.to_prompt_text()
    assert "CREATE TABLE subscriptions" in prompt
    assert "CREATE TABLE support_tickets" not in prompt
    assert "CREATE TABLE products" not in prompt
    assert "### Business Metric Definitions" in prompt
    assert "subscriptions.status = 'active'" in prompt


def test_metric_synonyms_match_mrr_aov_csat_and_gross_margin(
    catalog_and_semantic: tuple[SchemaCatalog, SemanticLayer],
) -> None:
    catalog, semantic = catalog_and_semantic
    pruner = SchemaPruner()

    aov_ctx = pruner(
        "What is our average order value (AOV) by customer region?",
        catalog,
        semantic,
    )
    assert "aov" in aov_ctx.matched_metric_names
    assert set(aov_ctx.selected_table_names) == {"customers", "orders"}
    assert len(aov_ctx.relevant_joins) == 1
    assert aov_ctx.relevant_joins[0].condition == "orders.customer_id = customers.customer_id"

    csat_ctx = pruner(
        "What is the average CSAT and ticket resolution time by priority?",
        catalog,
        semantic,
    )
    assert "avg_csat" in csat_ctx.matched_metric_names
    assert "avg_resolution_hours" in csat_ctx.matched_metric_names
    assert csat_ctx.selected_table_names == ["support_tickets"]

    sat_ctx = pruner(
        "Show customer satisfaction score by segment.",
        catalog,
        semantic,
    )
    assert "avg_csat" in sat_ctx.matched_metric_names
    assert set(sat_ctx.selected_table_names) == {"customers", "support_tickets"}

    margin_ctx = pruner(
        "Compute gross profit by product category.",
        catalog,
        semantic,
    )
    assert "gross_margin" in margin_ctx.matched_metric_names
    assert set(margin_ctx.selected_table_names) == {"orders", "products"}


def test_multi_hop_queries_preserve_bridge_tables(
    catalog_and_semantic: tuple[SchemaCatalog, SemanticLayer],
) -> None:
    catalog, semantic = catalog_and_semantic
    pruner = SchemaPruner()

    # customers (region) + products (product_name) -> must bridge through orders
    ctx_orders_bridge = pruner.prune(
        "Which product_name is most popular in each region?",
        catalog=catalog,
        semantic_layer=semantic,
    )
    assert "orders" in ctx_orders_bridge.selected_table_names
    assert "orders" in ctx_orders_bridge.bridge_tables
    assert set(ctx_orders_bridge.selected_table_names) == {"customers", "orders", "products"}
    join_conditions = {j.condition for j in ctx_orders_bridge.relevant_joins}
    assert "orders.customer_id = customers.customer_id" in join_conditions
    assert "orders.product_id = products.product_id" in join_conditions

    # subscriptions (churn rate) + support_tickets (priority) -> must bridge through customers
    ctx_customers_bridge = pruner.prune(
        "Compare subscription churn rate against Critical priority support tickets.",
        catalog=catalog,
        semantic_layer=semantic,
    )
    assert "customers" in ctx_customers_bridge.selected_table_names
    assert "customers" in ctx_customers_bridge.bridge_tables
    assert set(ctx_customers_bridge.selected_table_names) == {
        "customers",
        "subscriptions",
        "support_tickets",
    }


def test_ambiguous_question_falls_back_to_full_catalog(
    catalog_and_semantic: tuple[SchemaCatalog, SemanticLayer],
) -> None:
    catalog, semantic = catalog_and_semantic
    pruner = SchemaPruner()

    ctx = pruner.prune(
        "Give me a quick executive snapshot of everything.",
        catalog=catalog,
        semantic_layer=semantic,
    )

    assert ctx.fallback_used is True
    assert len(ctx.selected_tables) == catalog.tables.__len__() == 5
    assert set(ctx.selected_table_names) == set(catalog.table_names())
    assert ctx.reduction_pct == 0.0
    assert len(ctx.relevant_joins) == len(semantic.joins)
