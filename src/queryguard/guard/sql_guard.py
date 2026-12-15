"""sqlglot AST-based read-only SQL guard for DuckDB."""

from __future__ import annotations

import re
from typing import Final

import sqlglot
from pydantic import BaseModel, Field
from sqlglot import exp
from sqlglot.errors import SqlglotError

ALLOWED_ROOT_TYPES: Final[tuple[type[exp.Expr], ...]] = (
    exp.Select,
    exp.Union,
    exp.Intersect,
    exp.Except,
)

_BLOCKED_AST_NODE_NAMES: Final[tuple[str, ...]] = (
    "Insert",
    "Update",
    "Delete",
    "Drop",
    "Alter",
    "Create",
    "TruncateTable",
    "Copy",
    "Attach",
    "Detach",
    "Pragma",
    "Export",
    "Import",
    "Command",
    "Set",
    "Grant",
    "Revoke",
    "Merge",
    "LoadData",
    "Call",
    "Into",
    "Install",
    "Load",
    "Transaction",
    "Commit",
    "Rollback",
)

BLOCKED_AST_NODES: Final[tuple[type[exp.Expr], ...]] = tuple(
    cls for name in _BLOCKED_AST_NODE_NAMES if (cls := getattr(exp, name, None)) is not None
)

BLOCKED_COMMAND_KEYWORDS: Final[frozenset[str]] = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "ALTER",
        "CREATE",
        "TRUNCATE",
        "COPY",
        "ATTACH",
        "DETACH",
        "PRAGMA",
        "EXPORT",
        "IMPORT",
        "SET",
        "GRANT",
        "REVOKE",
        "MERGE",
        "LOAD",
        "INSTALL",
        "CALL",
        "EXEC",
        "EXECUTE",
    }
)

BLOCKED_FUNCTIONS: Final[frozenset[str]] = frozenset(
    {
        "read_csv",
        "read_csv_auto",
        "read_parquet",
        "read_json",
        "read_json_auto",
        "read_ndjson",
        "read_ndjson_auto",
        "read_text",
        "read_blob",
        "read_xlsx",
        "read_objects",
        "glob",
        "httpfs",
        "sqlite_attach",
        "sqlite_scan",
        "postgres_attach",
        "postgres_scan",
        "mysql_attach",
        "mysql_scan",
        "duckdb_secrets",
        "duckdb_settings",
        "duckdb_databases",
        "duckdb_extensions",
        "duckdb_tables",
        "duckdb_columns",
        "duckdb_functions",
        "duckdb_logs",
        "duckdb_memory",
        "duckdb_temporary_files",
        "current_setting",
        "sniff_csv",
        "query",
        "query_table",
        "st_read",
        "enable_profile",
        "getenv",
        "parquet_scan",
        "parquet_metadata",
        "parquet_schema",
        "parquet_file_metadata",
        "parquet_kv_metadata",
        "csv_scan",
        "json_scan",
        "iceberg_scan",
        "delta_scan",
    }
)

_BLOCKED_FUNCTION_PREFIXES: Final[tuple[str, ...]] = (
    "read_",
    "duckdb_",
    "pragma_",
    "sqlite_",
    "postgres_",
    "mysql_",
    "parquet_",
    "csv_",
    "iceberg_",
    "delta_",
)

_BLOCKED_FUNCTION_SUFFIXES: Final[tuple[str, ...]] = (
    "_scan",
    "_attach",
)

_BLOCKED_FUNC_CLASS_NAMES: Final[frozenset[str]] = frozenset(
    fn.replace("_", "") for fn in BLOCKED_FUNCTIONS
)


def _is_blocked_function_name(name: str) -> bool:
    """Return True if a normalized lowercase function name is disallowed."""
    if name in BLOCKED_FUNCTIONS:
        return True
    if name.startswith(_BLOCKED_FUNCTION_PREFIXES):
        return True
    if name.endswith(_BLOCKED_FUNCTION_SUFFIXES):
        return True
    return False

_LEADING_KEYWORD_RE: Final[re.Pattern[str]] = re.compile(r"^\s*([A-Za-z_]+)")
_FILE_TABLE_RE: Final[re.Pattern[str]] = re.compile(
    r"([/\\]|://|\.(?:csv|parquet|json|ndjson|tsv|txt|db|duckdb|xlsx)$)",
    re.IGNORECASE,
)


class SQLGuardError(ValueError):
    """Raised when a SQL statement fails read-only AST validation."""

    def __init__(self, reason: str, violations: list[str] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.violations = violations or []


class GuardResult(BaseModel):
    """Outcome of validating and sanitizing a SQL statement."""

    allowed: bool
    sanitized_sql: str | None = None
    reason: str | None = None
    violations: list[str] = Field(default_factory=list)


class SQLGuard:
    """AST-level read-only SQL validator and row-limit sanitizer."""

    def __init__(self, max_rows: int = 100, dialect: str = "duckdb") -> None:
        if max_rows <= 0:
            raise ValueError("max_rows must be a positive integer")
        self.max_rows = max_rows
        self.dialect = dialect

    def validate_and_sanitize(self, sql: str) -> GuardResult:
        """Validate that SQL is a single read-only query and enforce the outer row limit."""
        if not isinstance(sql, str) or not sql.strip():
            return GuardResult(
                allowed=False,
                reason="SQL query is empty.",
                violations=["empty_sql"],
            )

        try:
            parsed = sqlglot.parse(sql, read=self.dialect)
        except SqlglotError as exc:
            return GuardResult(
                allowed=False,
                reason=f"SQL parse error: {exc}",
                violations=["parse_error"],
            )

        statements = [stmt for stmt in parsed if stmt is not None]
        if len(statements) == 0:
            return GuardResult(
                allowed=False,
                reason="SQL contains no executable statements (comments or whitespace only).",
                violations=["empty_or_comments_only"],
            )

        if len(statements) != 1:
            return GuardResult(
                allowed=False,
                reason=f"Multi-statement SQL is not allowed ({len(statements)} statements found).",
                violations=["multi_statement"],
            )

        root = statements[0]
        violations: list[str] = []

        if not isinstance(root, ALLOWED_ROOT_TYPES):
            violations.append(f"disallowed_root:{type(root).__name__}")

        # Walk the entire AST to catch nested DDL/DML/admin statements and unsafe functions.
        for node in root.walk():
            if isinstance(node, BLOCKED_AST_NODES):
                violation = f"blocked_ast_node:{type(node).__name__}"
                if isinstance(node, exp.Command):
                    cmd_name = str(node.this or "").strip().upper()
                    if not cmd_name:
                        match = _LEADING_KEYWORD_RE.match(sql.strip())
                        cmd_name = match.group(1).upper() if match else "UNKNOWN"
                    violation = f"blocked_command:{cmd_name}"
                if violation not in violations:
                    violations.append(violation)

            # Block direct file-path table references in DuckDB (e.g. FROM '/etc/passwd')
            if isinstance(node, exp.Table):
                is_str_literal = isinstance(node.this, exp.Literal) and node.this.is_string
                is_file_ident = isinstance(node.this, exp.Identifier) and bool(
                    _FILE_TABLE_RE.search(node.this.name)
                )
                if is_str_literal or is_file_ident:
                    violation = "blocked_file_table_literal"
                    if violation not in violations:
                        violations.append(violation)

            # Inspect all function calls (built-in sqlglot Func subclasses and Anonymous calls)
            if isinstance(node, (exp.Func, exp.Anonymous)):
                func_candidates: set[str] = set()
                if isinstance(node, exp.Anonymous):
                    if node.name:
                        func_candidates.add(node.name.lower())
                else:
                    sql_name = node.sql_name()
                    if sql_name:
                        func_candidates.add(sql_name.lower())
                    if node.name:
                        func_candidates.add(node.name.lower())

                class_norm = type(node).__name__.lower()
                matched_func = next(
                    (name for name in sorted(func_candidates) if _is_blocked_function_name(name)),
                    None,
                )
                if matched_func is None and class_norm in _BLOCKED_FUNC_CLASS_NAMES:
                    matched_func = class_norm

                if matched_func is not None:
                    violation = f"blocked_function:{matched_func}"
                    if violation not in violations:
                        violations.append(violation)

            # Explicitly block LIMIT ... PERCENT / FETCH ... PERCENT row-cap bypass attempts
            if isinstance(node, (exp.Limit, exp.Fetch)):
                limit_options = node.args.get("limit_options")
                if limit_options is not None and limit_options.args.get("percent"):
                    violation = "blocked_limit_percent"
                    if violation not in violations:
                        violations.append(violation)

        # Fallback check for raw command keywords when sqlglot fell back to Command
        if isinstance(root, exp.Command):
            match = _LEADING_KEYWORD_RE.match(sql.strip())
            if match:
                kw = match.group(1).upper()
                if kw in BLOCKED_COMMAND_KEYWORDS:
                    kw_violation = f"blocked_keyword:{kw}"
                    if kw_violation not in violations:
                        violations.append(kw_violation)

        if violations:
            return GuardResult(
                allowed=False,
                reason=f"Query blocked by read-only SQL guard: {', '.join(violations)}",
                violations=violations,
            )

        sanitized_ast = self._enforce_limit(root.copy())
        sanitized_sql = sanitized_ast.sql(dialect=self.dialect)
        return GuardResult(
            allowed=True,
            sanitized_sql=sanitized_sql,
            reason=None,
            violations=[],
        )

    def _enforce_limit(self, root: exp.Expr) -> exp.Expr:
        """Inject or cap the outer LIMIT clause to at most self.max_rows."""
        limit_node = root.args.get("limit")
        if limit_node is None:
            if isinstance(root, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
                return root.limit(self.max_rows)
            return root

        if isinstance(limit_node, exp.Limit):
            limit_options = limit_node.args.get("limit_options")
            has_unsafe_option = bool(
                limit_options is not None
                and (
                    limit_options.args.get("percent")
                    or limit_options.args.get("with_ties")
                )
            )
            limit_expr = limit_node.expression
            if (
                not has_unsafe_option
                and isinstance(limit_expr, exp.Literal)
                and not limit_expr.is_string
            ):
                try:
                    requested = int(limit_expr.this)
                except (TypeError, ValueError):
                    requested = self.max_rows + 1
                if 0 <= requested <= self.max_rows:
                    return root

        # Cap oversized, negative, ALL, PERCENT, WITH TIES, FETCH, or non-literal limits
        root.set("limit", exp.Limit(expression=exp.Literal.number(self.max_rows)))
        return root
