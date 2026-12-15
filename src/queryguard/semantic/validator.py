"""Deterministic sqlglot AST semantic validator (zero LLM calls)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Literal

import sqlglot
from pydantic import BaseModel, Field
from sqlglot import exp
from sqlglot.errors import SqlglotError

from queryguard.semantic.layer import SemanticLayer


class SemanticIssue(BaseModel):
    """A semantic correctness issue detected statically from a SQL query AST."""

    code: str
    severity: Literal["error", "warning"]
    message: str
    repair_hint: str


class SemanticValidationResult(BaseModel):
    """Outcome of deterministic semantic validation."""

    valid: bool
    issues: list[SemanticIssue] = Field(default_factory=list)

    @property
    def errors(self) -> list[SemanticIssue]:
        """Return only blocking error-level semantic issues."""
        return [issue for issue in self.issues if issue.severity == "error"]

    @property
    def warnings(self) -> list[SemanticIssue]:
        """Return non-blocking warning-level semantic issues."""
        return [issue for issue in self.issues if issue.severity == "warning"]

    def format_repair_feedback(self) -> str:
        """Render blocking issues and actionable repair hints for SQL repair prompting."""
        lines: list[str] = ["Semantic validation failed:"]
        for issue in self.errors:
            lines.append(f"- [{issue.code}] {issue.message} Hint: {issue.repair_hint}")
        return "\n".join(lines)


def _iter_scope(node: exp.Expr | None) -> Iterator[exp.Expr]:
    """Yield nodes inside the current SELECT scope without descending into nested queries."""
    if node is None:
        return
    stack: list[exp.Expr] = [node]
    while stack:
        current = stack.pop()
        yield current
        for child in current.iter_expressions():
            if isinstance(child, (exp.Select, exp.Subquery, exp.Union, exp.Intersect, exp.Except)):
                continue
            stack.append(child)


def _unwrap_parens(node: exp.Expr | None) -> exp.Expr | None:
    current = node
    while isinstance(current, exp.Paren):
        current = current.this
    return current


def _is_csat_not_null_filter(where_clause: exp.Expr | None) -> bool:
    """Return True if a WHERE clause filters csat_score IS NOT NULL / NOT csat_score IS NULL."""
    if where_clause is None:
        return False

    for node in _iter_scope(where_clause):
        if isinstance(node, exp.Not):
            inner = _unwrap_parens(node.this)
            if isinstance(inner, exp.Is):
                left = _unwrap_parens(inner.this)
                right = _unwrap_parens(inner.expression)
                if (
                    isinstance(left, exp.Column)
                    and left.name.lower() == "csat_score"
                    and isinstance(right, exp.Null)
                ):
                    return True
                if (
                    isinstance(right, exp.Column)
                    and right.name.lower() == "csat_score"
                    and isinstance(left, exp.Null)
                ):
                    return True
    return False


class SemanticValidator:
    """Static AST semantic validator catching join fan-out, filter leaks, and invalid joins."""

    def __init__(self, semantic_layer: SemanticLayer, dialect: str = "duckdb") -> None:
        self.semantic_layer = semantic_layer
        self.dialect = dialect

    def _child_fact_tables(self) -> set[str]:
        declared = self.semantic_layer.fact_tables()
        if declared:
            return declared
        # Fallback if table_roles was omitted on a legacy SemanticLayer instance
        return {
            join.left_table
            for join in self.semantic_layer.joins
            if join.relationship.lower() == "many_to_one"
        }

    def _declared_join_pairs(self) -> set[tuple[str, str, str, str]]:
        pairs: set[tuple[str, str, str, str]] = set()
        for join in self.semantic_layer.joins:
            pairs.add((join.left_table, join.left_column, join.right_table, join.right_column))
            pairs.add((join.right_table, join.right_column, join.left_table, join.left_column))
        return pairs

    def _canonical_join_hint(self, left_table: str, right_table: str) -> str:
        relevant = [
            j.condition
            for j in self.semantic_layer.joins
            if {j.left_table, j.right_table} == {left_table, right_table}
        ]
        if relevant:
            return f"Use the canonical join key: {', '.join(relevant)}."
        return "Join tables only using declared foreign-key relationships in the schema."

    def validate(
        self,
        sql: str,
        matched_metrics: list[str] | None = None,
    ) -> SemanticValidationResult:
        """Validate a read-only SQL query AST against semantic layer rules."""
        if not isinstance(sql, str) or not sql.strip():
            return SemanticValidationResult(valid=True, issues=[])

        try:
            ast = sqlglot.parse_one(sql, read=self.dialect)
        except SqlglotError:
            # Syntax errors are handled downstream by SQLGuard / SafeSQLExecutor.
            return SemanticValidationResult(valid=True, issues=[])

        cte_names = {
            cte.alias_or_name.lower()
            for cte in ast.find_all(exp.CTE)
            if cte.alias_or_name
        }
        child_tables = self._child_fact_tables()
        known_tables = self.semantic_layer.known_tables()
        declared_join_pairs = self._declared_join_pairs()

        issues: list[SemanticIssue] = []
        seen_keys: set[tuple[str, str]] = set()

        def _add_issue(issue: SemanticIssue) -> None:
            key = (issue.code, issue.message)
            if key not in seen_keys:
                seen_keys.add(key)
                issues.append(issue)

        all_referenced_base_tables: set[str] = set()

        for select in ast.find_all(exp.Select):
            direct_base_tables: list[str] = []
            alias_to_base: dict[str, str] = {}

            sources: list[exp.Expr] = []
            from_clause = select.args.get("from_") or select.args.get("from")
            if from_clause is not None and from_clause.this is not None:
                sources.append(from_clause.this)
            for join_node in select.args.get("joins") or []:
                if join_node.this is not None:
                    sources.append(join_node.this)

            for src in sources:
                if isinstance(src, exp.Table):
                    base_name = src.name.lower()
                    alias_name = (src.alias or src.name).lower()
                    if base_name and base_name not in cte_names:
                        direct_base_tables.append(base_name)
                        all_referenced_base_tables.add(base_name)
                        alias_to_base[alias_name] = base_name
                        alias_to_base[base_name] = base_name

            # Rule 1: JOIN_FANOUT — >=2 direct child/fact tables + non-DISTINCT aggregation
            direct_facts = sorted({t for t in direct_base_tables if t in child_tables})
            if len(direct_facts) >= 2:
                has_non_distinct_agg = False
                agg_roots: list[exp.Expr] = list(select.expressions)
                having = select.args.get("having")
                if having is not None:
                    agg_roots.append(having)
                for root_expr in agg_roots:
                    for node in _iter_scope(root_expr):
                        if isinstance(node, (exp.Sum, exp.Avg, exp.Count)) and not isinstance(
                            node.this, exp.Distinct
                        ):
                            has_non_distinct_agg = True
                            break
                    if has_non_distinct_agg:
                        break

                if has_non_distinct_agg:
                    joined_str = ", ".join(direct_facts)
                    _add_issue(
                        SemanticIssue(
                            code="JOIN_FANOUT",
                            severity="error",
                            message=(
                                f"Direct join across multiple child/fact tables ({joined_str}) "
                                "with non-DISTINCT aggregation causes row-multiplication fan-out."
                            ),
                            repair_hint=(
                                "Pre-aggregate each child table in separate CTEs grouped by "
                                "`customer_id` before joining to `customers` to prevent "
                                "row-multiplication fan-out."
                            ),
                        )
                    )

            # Rule 2: METRIC_FILTER_LEAK — WHERE csat_score IS NOT NULL alongside other aggs
            has_csat_agg = False
            has_other_agg = False
            for expr in select.expressions:
                for node in _iter_scope(expr):
                    if isinstance(node, exp.AggFunc):
                        cols = [
                            col.name.lower()
                            for col in _iter_scope(node)
                            if isinstance(col, exp.Column)
                        ]
                        if "csat_score" in cols:
                            has_csat_agg = True
                        else:
                            has_other_agg = True

            if has_csat_agg and has_other_agg and _is_csat_not_null_filter(
                select.args.get("where")
            ):
                _add_issue(
                    SemanticIssue(
                        code="METRIC_FILTER_LEAK",
                        severity="error",
                        message=(
                            "WHERE clause filters `csat_score IS NOT NULL` in a query that also "
                            "aggregates other columns, dropping valid rows from those aggregations."
                        ),
                        repair_hint=(
                            "Remove `csat_score IS NOT NULL` from the `WHERE` clause; "
                            "`AVG(csat_score)` already ignores NULLs, and filtering in `WHERE` "
                            "drops valid rows from other aggregations."
                        ),
                    )
                )

            # Rule 3: UNDECLARED_JOIN — simple equality ON key mismatch between known tables
            if declared_join_pairs:
                for join_node in select.args.get("joins") or []:
                    on_expr = join_node.args.get("on")
                    if on_expr is None:
                        continue
                    for node in _iter_scope(on_expr):
                        if not isinstance(node, exp.EQ):
                            continue
                        left = _unwrap_parens(node.left)
                        right = _unwrap_parens(node.right)
                        if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
                            continue
                        l_alias = (left.table or "").lower()
                        r_alias = (right.table or "").lower()
                        if not l_alias or not r_alias:
                            continue
                        l_table = alias_to_base.get(l_alias)
                        r_table = alias_to_base.get(r_alias)
                        if (
                            l_table in known_tables
                            and r_table in known_tables
                            and l_table != r_table
                        ):
                            l_col = left.name.lower()
                            r_col = right.name.lower()
                            if (l_table, l_col, r_table, r_col) not in declared_join_pairs:
                                _add_issue(
                                    SemanticIssue(
                                        code="UNDECLARED_JOIN",
                                        severity="error",
                                        message=(
                                            f"Undeclared join predicate `{l_table}.{l_col} = "
                                            f"{r_table}.{r_col}` does not match canonical keys."
                                        ),
                                        repair_hint=self._canonical_join_hint(l_table, r_table),
                                    )
                                )

        # Rule 4: MISSING_METRIC_FILTER (warning) — mrr/arr on subscriptions without status ref
        normalized_metrics = {m.strip().lower() for m in (matched_metrics or []) if m}
        if (normalized_metrics & {"mrr", "arr"}) and "subscriptions" in all_referenced_base_tables:
            has_status_col = any(
                col.name.lower() == "status" for col in ast.find_all(exp.Column)
            )
            if not has_status_col:
                _add_issue(
                    SemanticIssue(
                        code="MISSING_METRIC_FILTER",
                        severity="warning",
                        message=(
                            "Query references `subscriptions` for MRR/ARR without referencing "
                            "`status` (canonical MRR/ARR requires `subscriptions.status = "
                            "'active'`)."
                        ),
                        repair_hint=(
                            "Add `WHERE subscriptions.status = 'active'` for active MRR/ARR."
                        ),
                    )
                )

        has_errors = any(issue.severity == "error" for issue in issues)
        return SemanticValidationResult(valid=not has_errors, issues=issues)
