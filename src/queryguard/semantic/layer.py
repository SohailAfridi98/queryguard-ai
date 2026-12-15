"""YAML business-metric semantic layer models and loader."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator


class MetricDefinition(BaseModel):
    """Canonical business metric definition with SQL formula, tables, filters, and synonyms."""

    name: str
    display_name: str
    description: str
    sql_formula: str
    tables: list[str] = Field(min_length=1)
    filters: list[str] = Field(default_factory=list)
    synonyms: list[str] = Field(default_factory=list)

    @field_validator("name", "display_name", "description", "sql_formula")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Metric string fields must be non-empty")
        return cleaned

    @field_validator("tables")
    @classmethod
    def _normalize_tables(cls, value: list[str]) -> list[str]:
        normalized = [table.strip().lower() for table in value if table.strip()]
        if not normalized:
            raise ValueError("Metric must reference at least one table")
        return normalized

    @field_validator("filters", "synonyms")
    @classmethod
    def _normalize_str_list(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item and item.strip()]

    def to_prompt_line(self) -> str:
        """Render a concise single-metric specification for LLM prompting."""
        tables_str = ", ".join(self.tables)
        filters_str = " AND ".join(self.filters) if self.filters else "None (include all rows)"
        return (
            f"- {self.name} ({self.display_name}): {self.description}\n"
            f"  Formula: {self.sql_formula}\n"
            f"  Tables: {tables_str} | Required filters: {filters_str}"
        )


class JoinRelationship(BaseModel):
    """Canonical join relationship between two database tables."""

    left_table: str
    left_column: str
    right_table: str
    right_column: str
    relationship: str = "many_to_one"
    description: str = ""

    @field_validator("left_table", "left_column", "right_table", "right_column")
    @classmethod
    def _normalize_ident(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not cleaned:
            raise ValueError("Join table and column names must be non-empty")
        return cleaned

    @property
    def condition(self) -> str:
        """Return the canonical SQL equality predicate for this join."""
        return f"{self.left_table}.{self.left_column} = {self.right_table}.{self.right_column}"

    def to_prompt_line(self) -> str:
        """Render a concise join hint line for LLM prompting."""
        if self.description:
            return f"- {self.condition} ({self.relationship}): {self.description}"
        return f"- {self.condition} ({self.relationship})"


class SemanticLayer(BaseModel):
    """Collection of canonical business metrics, join relationships, and table roles."""

    version: str = "1.0"
    table_roles: dict[str, Literal["fact", "dimension"]] = Field(default_factory=dict)
    metrics: list[MetricDefinition] = Field(default_factory=list)
    joins: list[JoinRelationship] = Field(default_factory=list)

    @field_validator("table_roles", mode="before")
    @classmethod
    def _normalize_table_roles(cls, value: object) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("table_roles must be a mapping of table_name -> 'fact' | 'dimension'")
        normalized: dict[str, str] = {}
        for raw_table, raw_role in value.items():
            table_key = str(raw_table).strip().lower()
            role_val = str(raw_role).strip().lower()
            if not table_key:
                raise ValueError("table_roles keys must be non-empty table names")
            normalized[table_key] = role_val
        return normalized

    def fact_tables(self) -> set[str]:
        """Return lowercase names of all child/fact tables declared in table_roles."""
        return {table for table, role in self.table_roles.items() if role == "fact"}

    def dimension_tables(self) -> set[str]:
        """Return lowercase names of all parent/dimension tables declared in table_roles."""
        return {table for table, role in self.table_roles.items() if role == "dimension"}

    def known_tables(self) -> set[str]:
        """Return all lowercase table names referenced in table_roles, metrics, or joins."""
        tables: set[str] = set(self.table_roles.keys())
        for metric in self.metrics:
            tables.update(metric.tables)
        for join in self.joins:
            tables.add(join.left_table)
            tables.add(join.right_table)
        return tables

    def metric_names(self) -> list[str]:
        """Return ordered canonical metric names."""
        return [metric.name for metric in self.metrics]

    def get_metric(self, name: str) -> MetricDefinition | None:
        """Look up a metric definition by canonical name (case-insensitive)."""
        lowered = name.strip().lower()
        for metric in self.metrics:
            if metric.name.lower() == lowered:
                return metric
        return None

    def joins_for_tables(self, tables: Iterable[str]) -> list[JoinRelationship]:
        """Return joins whose left and right tables are both present in ``tables``."""
        table_set = {t.strip().lower() for t in tables}
        return [
            join
            for join in self.joins
            if join.left_table in table_set and join.right_table in table_set
        ]

    def to_prompt_text(self) -> str:
        """Render all metrics and join relationships into a prompt-ready block."""
        sections: list[str] = []
        if self.metrics:
            metric_lines = ["### Business Metric Definitions"]
            metric_lines.extend(metric.to_prompt_line() for metric in self.metrics)
            sections.append("\n".join(metric_lines))
        if self.joins:
            join_lines = ["### Canonical Join Relationships"]
            join_lines.extend(join.to_prompt_line() for join in self.joins)
            sections.append("\n".join(join_lines))
        return "\n\n".join(sections)


def load_semantic_layer(path: str | Path) -> SemanticLayer:
    """Load and validate a SemanticLayer from a YAML file."""
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(f"Semantic layer file not found: {target}")

    with target.open("r", encoding="utf-8") as handle:
        raw_data = yaml.safe_load(handle)

    if not isinstance(raw_data, dict):
        raise ValueError(f"Expected a YAML mapping at the root of {target}")

    return SemanticLayer.model_validate(raw_data)
