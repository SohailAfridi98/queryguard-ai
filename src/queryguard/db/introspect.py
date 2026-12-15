"""Schema introspection for DuckDB databases and prompt formatting."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

import duckdb
from pydantic import BaseModel, Field


def _quote_ident(identifier: str) -> str:
    escaped = identifier.replace('"', '""')
    return f'"{escaped}"'


def _normalize_sample_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _format_sample_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, str):
        compact = value if len(value) <= 32 else f"{value[:29]}..."
        return repr(compact)
    return str(value)


class ColumnInfo(BaseModel):
    """Metadata and compact sample values for a single table column."""

    name: str
    data_type: str
    nullable: bool = True
    sample_values: list[Any] = Field(default_factory=list)


class TableInfo(BaseModel):
    """Metadata, row count, columns, and sample rows for a database table."""

    name: str
    row_count: int
    columns: list[ColumnInfo]
    sample_rows: list[dict[str, Any]] = Field(default_factory=list)


class SchemaCatalog(BaseModel):
    """Structured catalog of all introspected tables in a DuckDB database."""

    tables: list[TableInfo]

    def table_names(self) -> list[str]:
        """Return ordered table names in the catalog."""
        return [table.name for table in self.tables]

    def get_table(self, name: str) -> TableInfo | None:
        """Look up a table by name (case-insensitive)."""
        lowered = name.lower()
        for table in self.tables:
            if table.name.lower() == lowered:
                return table
        return None

    def to_prompt_text(self) -> str:
        """Render a concise, token-efficient DDL + sample-value summary for LLM prompting."""
        sections: list[str] = []
        for table in self.tables:
            lines: list[str] = [
                f"-- Table: {table.name} ({table.row_count} rows)",
                f"CREATE TABLE {table.name} (",
            ]
            col_count = len(table.columns)
            for idx, col in enumerate(table.columns):
                comma = "," if idx < col_count - 1 else ""
                null_hint = "" if col.nullable else " NOT NULL"
                sample_comment = ""
                if col.sample_values:
                    formatted = ", ".join(_format_sample_literal(v) for v in col.sample_values)
                    sample_comment = f" -- samples: {formatted}"
                lines.append(f"  {col.name} {col.data_type}{null_hint}{comma}{sample_comment}")
            lines.append(");")
            sections.append("\n".join(lines))
        return "\n\n".join(sections)


def introspect_schema(
    conn: duckdb.DuckDBPyConnection,
    sample_rows: int = 2,
) -> SchemaCatalog:
    """Introspect all base tables in DuckDB's main schema into a SchemaCatalog."""
    if sample_rows < 0:
        raise ValueError("sample_rows must be >= 0")

    table_rows = conn.execute(
        """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = 'main'
          AND table_type = 'BASE TABLE'
        ORDER BY table_name
        """
    ).fetchall()

    tables: list[TableInfo] = []

    for (table_name,) in table_rows:
        quoted_table = _quote_ident(table_name)
        count_row = conn.execute(f"SELECT COUNT(*) FROM {quoted_table}").fetchone()
        row_count = int(count_row[0]) if count_row else 0

        col_rows = conn.execute(
            """
            SELECT column_name, data_type, is_nullable
            FROM information_schema.columns
            WHERE table_schema = 'main'
              AND table_name = ?
            ORDER BY ordinal_position
            """,
            [table_name],
        ).fetchall()

        col_names = [row[0] for row in col_rows]
        sampled_records: list[dict[str, Any]] = []
        if sample_rows > 0 and col_names:
            raw_samples = conn.execute(
                f"SELECT * FROM {quoted_table} LIMIT {int(sample_rows)}"
            ).fetchall()
            for raw_row in raw_samples:
                sampled_records.append(
                    {
                        col_names[i]: _normalize_sample_value(raw_row[i])
                        for i in range(len(col_names))
                    }
                )

        columns: list[ColumnInfo] = []
        for col_name, data_type, is_nullable in col_rows:
            quoted_col = _quote_ident(col_name)
            sample_values: list[Any] = []
            if sample_rows > 0:
                # For compact categorical string columns, show up to 5 distinct values
                # so the LLM always sees exact enum spellings.
                upper_type = str(data_type).upper()
                is_text = any(tok in upper_type for tok in ("VARCHAR", "TEXT", "CHAR", "STRING"))
                distinct_limit = max(sample_rows, 5) if is_text else sample_rows

                distinct_rows = conn.execute(
                    f"""
                    SELECT DISTINCT {quoted_col}
                    FROM {quoted_table}
                    WHERE {quoted_col} IS NOT NULL
                    ORDER BY {quoted_col}
                    LIMIT {int(distinct_limit) + 1}
                    """
                ).fetchall()

                # If text column has > 5 distinct values (e.g. company_name), keep sample_rows
                if is_text and len(distinct_rows) > distinct_limit:
                    chosen = distinct_rows[:sample_rows]
                else:
                    chosen = distinct_rows[:distinct_limit]

                sample_values = [_normalize_sample_value(r[0]) for r in chosen]

            columns.append(
                ColumnInfo(
                    name=col_name,
                    data_type=str(data_type),
                    nullable=str(is_nullable).upper() == "YES",
                    sample_values=sample_values,
                )
            )

        tables.append(
            TableInfo(
                name=table_name,
                row_count=row_count,
                columns=columns,
                sample_rows=sampled_records,
            )
        )

    return SchemaCatalog(tables=tables)
