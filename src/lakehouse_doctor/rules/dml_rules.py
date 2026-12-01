"""Schema-aware DML and ETL SQL audit rules (LH201 - LH209)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from sqlglot import exp

from ..catalog import parse_table_ddl
from ..models import Catalog, ColumnInfo, Diagnostic, ParsedStatement, Severity, TableSchema
from ..parser import find_line_in_statement
from .base import AuditRule, RuleSpec, make_diagnostic

if TYPE_CHECKING:
    from ..config import DoctorConfig

_COMMON_PARTITION_COLS = {"dt", "ds", "pt", "p_date", "stat_date", "biz_date"}
_INSERT_HEADER_RE = re.compile(
    r"^\s*INSERT\s+(?:OVERWRITE\s+(?:TABLE\s+)?|INTO\s+(?:TABLE\s+)?)([`\w.]+)",
    re.IGNORECASE | re.DOTALL,
)


def _collect_cte_names(root: exp.Expression) -> set[str]:
    names: set[str] = set()
    for cte in root.find_all(exp.CTE):
        alias = cte.alias_or_name
        if alias:
            names.add(alias.lower())
    return names


def _resolve_select_tables(
    select: exp.Select,
    catalog: Catalog,
    cte_names: set[str],
) -> tuple[dict[str, TableSchema], list[tuple[str, TableSchema]]]:
    """Map local table aliases/names in a SELECT to Catalog `TableSchema` objects."""
    alias_map: dict[str, TableSchema] = {}
    referenced: list[tuple[str, TableSchema]] = []

    table_nodes: list[exp.Table] = []
    from_clause = select.args.get("from_")
    if from_clause and isinstance(from_clause.this, exp.Table):
        table_nodes.append(from_clause.this)
    for join in select.args.get("joins") or []:
        if isinstance(join.this, exp.Table):
            table_nodes.append(join.this)

    for tbl in table_nodes:
        raw_name = tbl.name
        if not raw_name:
            continue
        if not tbl.db and raw_name.lower() in cte_names:
            continue
        full_ref = f"{tbl.db}.{raw_name}" if tbl.db else raw_name
        schema = catalog.get(full_ref) or catalog.get(raw_name)
        if schema is None:
            continue

        alias = (tbl.alias or raw_name).lower()
        alias_map[alias] = schema
        alias_map.setdefault(raw_name.lower(), schema)
        referenced.append((alias, schema))

    return alias_map, referenced


def _resolve_column_schema(
    col: exp.Column,
    alias_map: dict[str, TableSchema],
) -> tuple[TableSchema | None, ColumnInfo | None]:
    """Resolve an `exp.Column` to `(TableSchema, ColumnInfo)` using local `alias_map`."""
    col_name = col.name
    if not col_name:
        return None, None
    qualifier = col.table.lower() if col.table else ""
    if qualifier:
        schema = alias_map.get(qualifier)
        if schema is None:
            return None, None
        return schema, schema.get_column(col_name)

    matches: list[tuple[TableSchema, ColumnInfo]] = []
    seen_tables: set[str] = set()
    for schema in alias_map.values():
        key = schema.full_name.lower()
        if key in seen_tables:
            continue
        seen_tables.add(key)
        col_info = schema.get_column(col_name)
        if col_info is not None:
            matches.append((schema, col_info))
    if len(matches) == 1:
        return matches[0]
    return None, None


def _predicate_roots(select: exp.Select) -> list[exp.Expression]:
    """Return WHERE and JOIN ON/MATCH predicate trees for a single SELECT."""
    roots: list[exp.Expression] = []
    where = select.args.get("where")
    if where is not None:
        roots.append(where)
    for join in select.args.get("joins") or []:
        on_expr = join.args.get("on")
        if on_expr is not None:
            roots.append(on_expr)
    return roots


def _is_partition_column(
    col: exp.Column,
    alias_map: dict[str, TableSchema],
    fallback_cols: set[str] | None = None,
) -> bool:
    schema, _ = _resolve_column_schema(col, alias_map)
    if schema is not None:
        return col.name.lower() in {p.lower() for p in schema.partition_columns}
    common = fallback_cols if fallback_cols is not None else _COMMON_PARTITION_COLS
    if not alias_map:
        return col.name.lower() in common
    # If table is unknown (external source not in DDL), still catch configured partition names
    return col.name.lower() in common


def _are_incompatible_types(left_family: str, right_family: str) -> bool:
    if left_family == "UNKNOWN" or right_family == "UNKNOWN":
        return False
    if left_family == right_family:
        return False
    numeric = {"INT", "DECIMAL", "FLOAT"}
    if left_family in numeric and right_family in numeric:
        return False
    temporal = {"DATE", "TIMESTAMP"}
    return not (left_family in temporal and right_family in temporal)


class PartitionPruningDisabledRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH201",
        severity=Severity.CRITICAL,
        title="Partition pruning disabled by function wrap",
        description="Wrapping a partition column in a function inside WHERE/ON forces a full-partition scan.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None or parse_table_ddl(stmt) is not None:
            return []

        fallback_cols = (
            set(config.audit.partition_columns)
            if config is not None
            else _COMMON_PARTITION_COLS
        )
        cte_names = _collect_cte_names(stmt.expression)
        diagnostics: list[Diagnostic] = []
        seen: set[tuple[int, str]] = set()
        arith_types = (exp.Add, exp.Sub, exp.Mul, exp.Div)

        for select in stmt.expression.find_all(exp.Select):
            alias_map, _ = _resolve_select_tables(select, catalog, cte_names)
            for pred in _predicate_roots(select):
                pred_anchor = r"\bWHERE\b" if isinstance(pred, exp.Where) else r"\bON\b"
                pred_min_line = find_line_in_statement(stmt, re.compile(pred_anchor, re.IGNORECASE))
                for node in pred.walk():
                    is_scalar_func = isinstance(node, exp.Func) and not isinstance(
                        node, (exp.Connector, exp.Predicate, exp.Unary, exp.Paren)
                    )
                    if not (is_scalar_func or isinstance(node, arith_types)):
                        continue
                    for col in node.find_all(exp.Column):
                        if not _is_partition_column(col, alias_map, fallback_cols):
                            continue
                        func_sql = node.sql()
                        line = find_line_in_statement(stmt, func_sql, min_line=pred_min_line)
                        if line == stmt.start_line:
                            line = find_line_in_statement(
                                stmt,
                                re.compile(
                                    rf"\b\w+\s*\([^)]*\b{re.escape(col.name)}\b",
                                    re.IGNORECASE,
                                ),
                                min_line=pred_min_line,
                            )
                        if line == stmt.start_line:
                            line = find_line_in_statement(stmt, col.sql(), min_line=pred_min_line)
                        key = (line, col.name.lower())
                        if key in seen:
                            continue
                        seen.add(key)
                        diagnostics.append(
                            make_diagnostic(
                                self.spec,
                                stmt,
                                line,
                                f"Partition column `{col.sql()}` is wrapped in `{func_sql}`, disabling partition pruning.",
                                f"Rewrite using a half-open range predicate directly on `{col.sql()}` (e.g. `{col.sql()} >= '2026-11-01' AND {col.sql()} < '2026-12-01'`).",
                            )
                        )
        return diagnostics


class MissingPartitionFilterRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH202",
        severity=Severity.CRITICAL,
        title="Missing partition filter on partitioned table",
        description="Querying a partitioned table without filtering on its partition column scans all historical partitions.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None or parse_table_ddl(stmt) is not None:
            return []

        cte_names = _collect_cte_names(stmt.expression)
        diagnostics: list[Diagnostic] = []
        seen: set[str] = set()

        for select in stmt.expression.find_all(exp.Select):
            alias_map, referenced = _resolve_select_tables(select, catalog, cte_names)
            if not referenced:
                continue

            # Collect referenced columns across WHERE + JOIN ON of this SELECT (and nested predicate subqueries)
            pred_cols: list[exp.Column] = []
            for pred in _predicate_roots(select):
                pred_cols.extend(pred.find_all(exp.Column))

            for alias, schema in referenced:
                if not schema.partition_columns:
                    continue
                part_set = {p.lower() for p in schema.partition_columns}

                has_filter = False
                for col in pred_cols:
                    if col.name.lower() not in part_set:
                        continue
                    qualifier = col.table.lower() if col.table else ""
                    if not qualifier or qualifier == alias or qualifier == schema.name.lower():
                        has_filter = True
                        break

                if not has_filter and schema.name.lower() not in seen:
                    seen.add(schema.name.lower())
                    line = find_line_in_statement(
                        stmt,
                        re.compile(rf"\b(?:FROM|JOIN)\s+[`\w.]*{re.escape(schema.name)}\b", re.IGNORECASE),
                    )
                    if line == stmt.start_line:
                        line = find_line_in_statement(stmt, schema.name)
                    parts_str = ", ".join(schema.partition_columns)
                    diagnostics.append(
                        make_diagnostic(
                            self.spec,
                            stmt,
                            line,
                            f"Partitioned table `{schema.name}` (partitioned by `{parts_str}`) is scanned without a partition predicate.",
                            f"Add a filter on `{parts_str}` in `WHERE` (or `JOIN ... ON` for outer-joined tables).",
                        )
                    )
        return diagnostics


class ImplicitTypeCastRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH203",
        severity=Severity.CRITICAL,
        title="Implicit type cast in JOIN/WHERE comparison",
        description="Comparing columns of incompatible types forces runtime casts, degrades performance, and breaks colocate joins.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None or parse_table_ddl(stmt) is not None:
            return []

        cte_names = _collect_cte_names(stmt.expression)
        diagnostics: list[Diagnostic] = []
        seen: set[tuple[int, str]] = set()

        for select in stmt.expression.find_all(exp.Select):
            alias_map, _ = _resolve_select_tables(select, catalog, cte_names)
            if not alias_map:
                continue

            for pred in _predicate_roots(select):
                for cmp_node in pred.find_all((exp.EQ, exp.NEQ, exp.NullSafeEQ)):
                    left = cmp_node.left
                    right = cmp_node.right
                    if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                        continue

                    l_schema, l_col = _resolve_column_schema(left, alias_map)
                    r_schema, r_col = _resolve_column_schema(right, alias_map)
                    if not (l_schema and l_col and r_schema and r_col):
                        continue

                    if _are_incompatible_types(l_col.normalized_type, r_col.normalized_type):
                        cmp_sql = cmp_node.sql()
                        line = find_line_in_statement(stmt, cmp_sql)
                        key = (line, cmp_sql)
                        if key in seen:
                            continue
                        seen.add(key)
                        diagnostics.append(
                            make_diagnostic(
                                self.spec,
                                stmt,
                                line,
                                (
                                    f"Implicit cast in `{cmp_sql}`: "
                                    f"`{l_schema.name}.{l_col.name}` ({l_col.data_type}) vs "
                                    f"`{r_schema.name}.{r_col.name}` ({r_col.data_type})."
                                ),
                                f"Align column types in DDL or explicitly `CAST({left.sql()} AS {r_col.data_type})` before joining.",
                            )
                        )
        return diagnostics


class SelectStarRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH204",
        severity=Severity.WARNING,
        title="SELECT * used in query",
        description="SELECT * breaks columnar pruning and makes downstream schemas fragile to upstream column additions.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None or parse_table_ddl(stmt) is not None:
            return []

        diagnostics: list[Diagnostic] = []
        seen_lines: set[int] = set()
        for select in stmt.expression.find_all(exp.Select):
            for proj in select.expressions:
                if isinstance(proj, exp.Star) or (
                    isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star)
                ):
                    line = find_line_in_statement(stmt, proj.sql())
                    if line in seen_lines:
                        continue
                    seen_lines.add(line)
                    diagnostics.append(
                        make_diagnostic(
                            self.spec,
                            stmt,
                            line,
                            f"Avoid `{proj.sql()}` in production ETL pipelines.",
                            "Explicitly list only the required columns to enable columnar pruning and protect downstream contracts.",
                        )
                    )
        return diagnostics


class InsertWithoutColumnListRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH205",
        severity=Severity.WARNING,
        title="INSERT without explicit target column list",
        description="Positional INSERT silently corrupts data or fails whenever target table columns are added or reordered.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None:
            return []

        has_insert = isinstance(stmt.expression, exp.Insert)
        header = _INSERT_HEADER_RE.match(stmt.sql)
        if not has_insert and not header:
            return []

        if isinstance(stmt.expression, exp.Insert):
            if isinstance(stmt.expression.this, exp.Schema):
                return []
            target_name = stmt.expression.this.name if isinstance(stmt.expression.this, exp.Table) else "target_table"
        else:
            # Fallback check if parsed as Command
            rest = stmt.sql[header.end() :].lstrip()
            if rest.startswith("("):
                return []
            target_name = header.group(1)

        return [
            make_diagnostic(
                self.spec,
                stmt,
                stmt.start_line,
                f"INSERT into `{target_name}` omits explicit target column list.",
                f"Specify target columns explicitly: `INSERT ... {target_name} (col1, col2, ...) SELECT ...`.",
            )
        ]


class UnconstrainedJoinRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH206",
        severity=Severity.CRITICAL,
        title="Unconstrained JOIN / Cartesian product risk",
        description="CROSS JOIN or JOIN without an ON/USING predicate multiplies row counts and risks cluster OOM.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None or parse_table_ddl(stmt) is not None:
            return []

        diagnostics: list[Diagnostic] = []
        for select in stmt.expression.find_all(exp.Select):
            for join in select.args.get("joins") or []:
                on_expr = join.args.get("on")
                using_expr = join.args.get("using")
                is_cross = (join.kind or "").upper() == "CROSS"
                trivial_on = False
                if isinstance(on_expr, exp.EQ) and isinstance(on_expr.left, exp.Literal) and isinstance(on_expr.right, exp.Literal):
                    trivial_on = on_expr.left.sql() == on_expr.right.sql()
                elif isinstance(on_expr, exp.Boolean) and on_expr.this is True:
                    trivial_on = True

                if (on_expr is None and using_expr is None) or is_cross or trivial_on:
                    line = find_line_in_statement(stmt, join.this.sql() if join.this else "JOIN")
                    diagnostics.append(
                        make_diagnostic(
                            self.spec,
                            stmt,
                            line,
                            f"Unconstrained join detected (`{join.sql()}`).",
                            "Add a selective `ON` join condition on business keys or verify if a cross product is strictly required.",
                        )
                    )
        return diagnostics


class OrderByWithoutLimitRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH207",
        severity=Severity.WARNING,
        title="Global ORDER BY without LIMIT",
        description="Sorting an entire result set without LIMIT forces single-node merge sort in Doris/StarRocks/Spark.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None or parse_table_ddl(stmt) is not None:
            return []

        top_select: exp.Select | None = None
        if isinstance(stmt.expression, exp.Select):
            top_select = stmt.expression
        elif isinstance(stmt.expression, exp.Insert) and isinstance(stmt.expression.expression, exp.Select):
            top_select = stmt.expression.expression

        if top_select is None:
            return []

        if top_select.args.get("order") is not None and top_select.args.get("limit") is None:
            line = find_line_in_statement(stmt, "ORDER BY")
            return [
                make_diagnostic(
                    self.spec,
                    stmt,
                    line,
                    "Top-level `ORDER BY` has no `LIMIT`, causing an expensive global sort.",
                    "Remove `ORDER BY` inside batch ETL `INSERT` statements, or add `LIMIT N` for Top-N queries.",
                )
            ]
        return []


class MultipleCountDistinctRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH208",
        severity=Severity.WARNING,
        title="Multiple COUNT(DISTINCT ...) in single SELECT",
        description="Multiple COUNT(DISTINCT) expressions expand data shuffling or serialize aggregation in OLAP engines.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None or parse_table_ddl(stmt) is not None:
            return []

        diagnostics: list[Diagnostic] = []
        for select in stmt.expression.find_all(exp.Select):
            distinct_counts = 0
            for proj in select.expressions:
                for cnt in proj.find_all(exp.Count):
                    if isinstance(cnt.this, exp.Distinct):
                        distinct_counts += 1
            if distinct_counts >= 2:
                line = find_line_in_statement(stmt, "COUNT")
                diagnostics.append(
                    make_diagnostic(
                        self.spec,
                        stmt,
                        line,
                        f"Found {distinct_counts} `COUNT(DISTINCT ...)` metrics in a single SELECT.",
                        "Consider `BITMAP_UNION_COUNT` / `NDV` (Doris/StarRocks) or split via GROUPING SETS / pre-aggregation.",
                    )
                )
        return diagnostics


class LeadingWildcardLikeRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH209",
        severity=Severity.INFO,
        title="Leading wildcard in LIKE pattern",
        description="Patterns starting with `%` cannot utilize prefix/ngram inverted indexes cleanly.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None or parse_table_ddl(stmt) is not None:
            return []

        diagnostics: list[Diagnostic] = []
        for like_node in stmt.expression.find_all((exp.Like, exp.ILike)):
            rhs = like_node.expression
            if isinstance(rhs, exp.Literal) and rhs.is_string and str(rhs.this).startswith("%"):
                line = find_line_in_statement(stmt, like_node.sql())
                diagnostics.append(
                    make_diagnostic(
                        self.spec,
                        stmt,
                        line,
                        f"Leading wildcard pattern `{like_node.sql()}` prevents prefix index lookup.",
                        "Use Doris `MATCH_ANY` / inverted tokenized index or avoid leading `%` where possible.",
                    )
                )
        return diagnostics


DML_RULES: list[AuditRule] = [
    PartitionPruningDisabledRule(),
    MissingPartitionFilterRule(),
    ImplicitTypeCastRule(),
    SelectStarRule(),
    InsertWithoutColumnListRule(),
    UnconstrainedJoinRule(),
    OrderByWithoutLimitRule(),
    MultipleCountDistinctRule(),
    LeadingWildcardLikeRule(),
]
