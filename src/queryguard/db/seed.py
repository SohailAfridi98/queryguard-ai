"""Deterministic synthetic B2B SaaS & commerce DuckDB dataset generator."""

from __future__ import annotations

import argparse
import random
from datetime import date, timedelta
from pathlib import Path
from typing import Final

import duckdb

from queryguard.config import get_settings

SEGMENTS: Final[tuple[str, ...]] = ("Enterprise", "Mid-Market", "SMB")
SEGMENT_WEIGHTS: Final[tuple[float, ...]] = (0.25, 0.35, 0.40)

REGIONS: Final[tuple[str, ...]] = ("North America", "Europe", "APAC", "LATAM")
REGION_WEIGHTS: Final[tuple[float, ...]] = (0.45, 0.28, 0.17, 0.10)

PLAN_TIERS: Final[tuple[str, ...]] = ("Starter", "Growth", "Business", "Enterprise")

SUBSCRIPTION_STATUSES: Final[tuple[str, ...]] = ("active", "churned", "paused")
SUBSCRIPTION_STATUS_WEIGHTS: Final[tuple[float, ...]] = (0.68, 0.22, 0.10)

ORDER_STATUSES: Final[tuple[str, ...]] = ("completed", "refunded", "cancelled")
ORDER_STATUS_WEIGHTS: Final[tuple[float, ...]] = (0.80, 0.12, 0.08)

TICKET_PRIORITIES: Final[tuple[str, ...]] = ("Low", "Medium", "High", "Critical")
TICKET_PRIORITY_WEIGHTS: Final[tuple[float, ...]] = (0.30, 0.40, 0.22, 0.08)

TICKET_CATEGORIES: Final[tuple[str, ...]] = (
    "Billing",
    "Technical",
    "Onboarding",
    "Security",
    "Feature Request",
)

_COMPANY_PREFIXES: Final[tuple[str, ...]] = (
    "Apex",
    "Beacon",
    "Cobalt",
    "Delta",
    "Evergreen",
    "Frontier",
    "Granite",
    "Harbor",
    "Ironclad",
    "Juniper",
    "Keystone",
    "Lumina",
    "Meridian",
    "Northstar",
    "Obsidian",
    "Pinnacle",
    "Quantum",
    "Redwood",
    "Silverline",
    "Summit",
    "Titan",
    "Vanguard",
    "Vertex",
    "Zenith",
)

_COMPANY_SUFFIXES: Final[tuple[str, ...]] = (
    "Analytics",
    "Cloud",
    "Data",
    "Digital",
    "Dynamics",
    "Financial",
    "Health",
    "Industries",
    "Labs",
    "Logistics",
    "Networks",
    "Partners",
    "Platforms",
    "Robotics",
    "Security",
    "Software",
    "Solutions",
    "Systems",
    "Technologies",
    "Ventures",
)

_PRODUCTS_CATALOG: Final[tuple[tuple[str, str, float, float], ...]] = (
    ("QueryGuard Core License", "Core Platform", 450.00, 120.00),
    ("QueryGuard Enterprise Seat Pack", "Core Platform", 1200.00, 310.00),
    ("Dedicated Compute Cluster", "Core Platform", 2400.00, 890.00),
    ("High-Availability Failover Node", "Core Platform", 1850.00, 620.00),
    ("Executive BI Dashboard Suite", "Analytics", 650.00, 180.00),
    ("Predictive Forecasting Module", "Analytics", 950.00, 290.00),
    ("Real-Time Streaming Pipeline", "Analytics", 1400.00, 460.00),
    ("Semantic Metrics Layer", "Analytics", 780.00, 210.00),
    ("SSO & SCIM Identity Pack", "Security", 520.00, 110.00),
    ("Audit Trail & Compliance Vault", "Security", 890.00, 240.00),
    ("PII Masking & Governance Guard", "Security", 1150.00, 320.00),
    ("Private VPC Peering Connector", "Security", 1500.00, 480.00),
    ("Snowflake Bi-Directional Sync", "Integrations", 600.00, 175.00),
    ("Salesforce Revenue Connector", "Integrations", 480.00, 130.00),
    ("Slack & Teams Alert Bot", "Integrations", 250.00, 65.00),
    ("Webhook Automation Engine", "Integrations", 390.00, 105.00),
    ("Onboarding Quickstart Package", "Services", 2500.00, 1150.00),
    ("Custom SQL Migration Workshop", "Services", 3200.00, 1480.00),
    ("Dedicated Solutions Architect Pack", "Services", 4800.00, 2300.00),
    ("Annual Security Architecture Review", "Services", 2900.00, 1250.00),
)

_MRR_RANGES: Final[dict[str, tuple[int, int]]] = {
    "Starter": (200, 500),
    "Growth": (750, 1600),
    "Business": (2200, 4800),
    "Enterprise": (6500, 16000),
}

_DDL_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE customers (
        customer_id INTEGER PRIMARY KEY,
        company_name VARCHAR NOT NULL,
        segment VARCHAR NOT NULL,
        region VARCHAR NOT NULL,
        signup_date DATE NOT NULL,
        plan_tier VARCHAR NOT NULL
    )
    """,
    """
    CREATE TABLE products (
        product_id INTEGER PRIMARY KEY,
        product_name VARCHAR NOT NULL,
        category VARCHAR NOT NULL,
        unit_price DOUBLE NOT NULL,
        cost_price DOUBLE NOT NULL
    )
    """,
    """
    CREATE TABLE subscriptions (
        subscription_id INTEGER PRIMARY KEY,
        customer_id INTEGER NOT NULL,
        plan_tier VARCHAR NOT NULL,
        mrr_usd DOUBLE NOT NULL,
        status VARCHAR NOT NULL,
        start_date DATE NOT NULL,
        end_date DATE
    )
    """,
    """
    CREATE TABLE orders (
        order_id INTEGER PRIMARY KEY,
        customer_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        order_date DATE NOT NULL,
        quantity INTEGER NOT NULL,
        gross_amount DOUBLE NOT NULL,
        discount_amount DOUBLE NOT NULL,
        net_amount DOUBLE NOT NULL,
        status VARCHAR NOT NULL
    )
    """,
    """
    CREATE TABLE support_tickets (
        ticket_id INTEGER PRIMARY KEY,
        customer_id INTEGER NOT NULL,
        created_date DATE NOT NULL,
        priority VARCHAR NOT NULL,
        category VARCHAR NOT NULL,
        resolution_hours DOUBLE NOT NULL,
        csat_score INTEGER
    )
    """,
)


def _random_date(rng: random.Random, start: date, end: date) -> date:
    """Return a uniformly sampled date between start and end (inclusive)."""
    if end <= start:
        return start
    delta_days = (end - start).days
    return start + timedelta(days=rng.randint(0, delta_days))


def _pick_plan_for_segment(rng: random.Random, segment: str) -> str:
    if segment == "Enterprise":
        return rng.choices(("Business", "Enterprise"), weights=(0.30, 0.70), k=1)[0]
    if segment == "Mid-Market":
        return rng.choices(("Growth", "Business", "Enterprise"), weights=(0.45, 0.45, 0.10), k=1)[
            0
        ]
    return rng.choices(("Starter", "Growth", "Business"), weights=(0.55, 0.35, 0.10), k=1)[0]


def _pick_mrr(rng: random.Random, plan_tier: str) -> float:
    low, high = _MRR_RANGES[plan_tier]
    # Round to nearest $50 for realistic B2B SaaS pricing
    raw = rng.randint(low, high)
    return float(round(raw / 50) * 50)


def _generate_company_names(rng: random.Random, count: int) -> list[str]:
    combos = [f"{p} {s}" for p in _COMPANY_PREFIXES for s in _COMPANY_SUFFIXES]
    rng.shuffle(combos)
    return combos[:count]


def seed_connection(
    conn: duckdb.DuckDBPyConnection,
    seed: int = 42,
    *,
    num_customers: int = 120,
    num_subscriptions: int = 150,
    num_orders: int = 600,
    num_tickets: int = 250,
) -> dict[str, int]:
    """Create and populate the 5 enterprise tables on an open DuckDB connection."""
    rng = random.Random(seed)

    for table in ("support_tickets", "orders", "subscriptions", "products", "customers"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")

    for ddl in _DDL_STATEMENTS:
        conn.execute(ddl)

    # 1. Customers (2024-01-01 to 2026-06-30)
    company_names = _generate_company_names(rng, num_customers)
    signup_start = date(2024, 1, 1)
    signup_end = date(2026, 6, 30)
    max_activity_date = date(2026, 10, 31)

    customers_rows: list[tuple[int, str, str, str, date, str]] = []
    customer_meta: dict[int, tuple[str, date, str]] = {}

    for customer_id in range(1, num_customers + 1):
        segment = rng.choices(SEGMENTS, weights=SEGMENT_WEIGHTS, k=1)[0]
        region = rng.choices(REGIONS, weights=REGION_WEIGHTS, k=1)[0]
        signup_date = _random_date(rng, signup_start, signup_end)
        plan_tier = _pick_plan_for_segment(rng, segment)
        customers_rows.append(
            (customer_id, company_names[customer_id - 1], segment, region, signup_date, plan_tier)
        )
        customer_meta[customer_id] = (segment, signup_date, plan_tier)

    conn.executemany(
        "INSERT INTO customers VALUES (?, ?, ?, ?, ?, ?)",
        customers_rows,
    )

    # 2. Products (20 rows)
    products_rows: list[tuple[int, str, str, float, float]] = [
        (idx, name, category, unit_price, cost_price)
        for idx, (name, category, unit_price, cost_price) in enumerate(_PRODUCTS_CATALOG, start=1)
    ]
    conn.executemany(
        "INSERT INTO products VALUES (?, ?, ?, ?, ?)",
        products_rows,
    )

    # 3. Subscriptions (~150 rows; every customer gets at least one)
    subscriptions_rows: list[tuple[int, int, str, float, str, date, date | None]] = []
    sub_customer_ids = list(range(1, num_customers + 1)) + [
        rng.randint(1, num_customers) for _ in range(max(0, num_subscriptions - num_customers))
    ]

    for sub_id, customer_id in enumerate(sub_customer_ids[:num_subscriptions], start=1):
        segment, signup_date, base_plan = customer_meta[customer_id]
        plan_tier = base_plan if sub_id <= num_customers else _pick_plan_for_segment(rng, segment)
        mrr_usd = _pick_mrr(rng, plan_tier)
        status = rng.choices(SUBSCRIPTION_STATUSES, weights=SUBSCRIPTION_STATUS_WEIGHTS, k=1)[0]

        earliest_start = signup_date
        latest_start = min(
            max_activity_date - timedelta(days=30),
            signup_date + timedelta(days=270),
        )
        start_date = _random_date(rng, earliest_start, max(earliest_start, latest_start))

        end_date: date | None
        if status == "churned":
            min_end = min(max_activity_date, start_date + timedelta(days=30))
            max_end = min(max_activity_date, start_date + timedelta(days=420))
            end_date = _random_date(rng, min_end, max(min_end, max_end))
        elif status == "paused" and rng.random() < 0.25:
            min_end = min(max_activity_date, start_date + timedelta(days=30))
            end_date = _random_date(rng, min_end, max_activity_date)
        else:
            # Active and most paused subscriptions have NULL end_date
            end_date = None

        subscriptions_rows.append(
            (sub_id, customer_id, plan_tier, mrr_usd, status, start_date, end_date)
        )

    conn.executemany(
        "INSERT INTO subscriptions VALUES (?, ?, ?, ?, ?, ?, ?)",
        subscriptions_rows,
    )

    # 4. Orders (~600 rows across 2024-2026)
    orders_rows: list[tuple[int, int, int, date, int, float, float, float, str]] = []
    discount_rates = (0.0, 0.0, 0.0, 0.05, 0.10, 0.15, 0.20)

    for order_id in range(1, num_orders + 1):
        customer_id = rng.randint(1, num_customers)
        segment, signup_date, _ = customer_meta[customer_id]
        product_id = rng.randint(1, len(products_rows))
        unit_price = products_rows[product_id - 1][3]

        order_date = _random_date(rng, signup_date, max_activity_date)
        if segment == "Enterprise":
            quantity = rng.randint(2, 15)
        elif segment == "Mid-Market":
            quantity = rng.randint(1, 10)
        else:
            quantity = rng.randint(1, 5)

        gross_amount = round(quantity * unit_price, 2)
        discount_rate = rng.choice(discount_rates)
        discount_amount = round(gross_amount * discount_rate, 2)
        net_amount = round(gross_amount - discount_amount, 2)
        status = rng.choices(ORDER_STATUSES, weights=ORDER_STATUS_WEIGHTS, k=1)[0]

        orders_rows.append(
            (
                order_id,
                customer_id,
                product_id,
                order_date,
                quantity,
                gross_amount,
                discount_amount,
                net_amount,
                status,
            )
        )

    conn.executemany(
        "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        orders_rows,
    )

    # 5. Support tickets (~250 rows with realistic NULLs in csat_score)
    tickets_rows: list[tuple[int, int, date, str, str, float, int | None]] = []
    resolution_ranges: dict[str, tuple[float, float]] = {
        "Critical": (1.0, 12.0),
        "High": (3.0, 28.0),
        "Medium": (6.0, 54.0),
        "Low": (12.0, 96.0),
    }

    for ticket_id in range(1, num_tickets + 1):
        customer_id = rng.randint(1, num_customers)
        _, signup_date, _ = customer_meta[customer_id]
        created_date = _random_date(rng, signup_date, max_activity_date)
        priority = rng.choices(TICKET_PRIORITIES, weights=TICKET_PRIORITY_WEIGHTS, k=1)[0]
        category = rng.choice(TICKET_CATEGORIES)

        low_h, high_h = resolution_ranges[priority]
        resolution_hours = round(rng.uniform(low_h, high_h), 1)

        # ~20% unanswered CSAT surveys -> NULL
        if rng.random() < 0.20:
            csat_score = None
        else:
            # Slightly lower CSAT when resolution takes longer
            if resolution_hours <= 16.0:
                csat_score = rng.choices((3, 4, 5), weights=(0.15, 0.35, 0.50), k=1)[0]
            elif resolution_hours <= 48.0:
                csat_score = rng.choices((2, 3, 4, 5), weights=(0.10, 0.25, 0.40, 0.25), k=1)[0]
            else:
                csat_score = rng.choices(
                    (1, 2, 3, 4, 5), weights=(0.15, 0.25, 0.30, 0.20, 0.10), k=1
                )[0]

        tickets_rows.append(
            (ticket_id, customer_id, created_date, priority, category, resolution_hours, csat_score)
        )

    conn.executemany(
        "INSERT INTO support_tickets VALUES (?, ?, ?, ?, ?, ?, ?)",
        tickets_rows,
    )

    return {
        "customers": len(customers_rows),
        "products": len(products_rows),
        "subscriptions": len(subscriptions_rows),
        "orders": len(orders_rows),
        "support_tickets": len(tickets_rows),
    }


def seed_database(
    db_path: str | Path = ":memory:",
    seed: int = 42,
    overwrite: bool = False,
) -> duckdb.DuckDBPyConnection | Path:
    """Seed a deterministic DuckDB database.

    When ``db_path == ":memory:"``, returns the open DuckDB connection.
    When ``db_path`` is a filesystem path, materializes the database, closes the write
    connection so subsequent read-only executors can open it without lock conflicts, and
    returns the resolved ``Path``.
    """
    if str(db_path) == ":memory:":
        conn = duckdb.connect(":memory:")
        seed_connection(conn, seed=seed)
        return conn

    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    if target.exists():
        if not overwrite:
            return target
        target.unlink()
        wal_path = Path(f"{target}.wal")
        if wal_path.exists():
            wal_path.unlink()

    conn = duckdb.connect(str(target))
    try:
        seed_connection(conn, seed=seed)
    finally:
        conn.close()

    return target


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint to materialize the synthetic DuckDB dataset on disk."""
    settings = get_settings()
    parser = argparse.ArgumentParser(
        description="Seed the deterministic QueryGuard AI synthetic DuckDB database."
    )
    parser.add_argument(
        "--db-path",
        default=settings.duckdb_path,
        help=f"Target DuckDB file path (default: {settings.duckdb_path})",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic random seed (default: 42)",
    )
    parser.add_argument(
        "--no-overwrite",
        action="store_true",
        help="Keep existing database file instead of recreating it.",
    )
    args = parser.parse_args(argv)

    result = seed_database(
        db_path=args.db_path,
        seed=args.seed,
        overwrite=not args.no_overwrite,
    )
    print(f"Seeded DuckDB database at {result} (seed={args.seed})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
