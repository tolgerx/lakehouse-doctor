"""Schema-aware DML and SQL syntax/semantic audit rules (LH001, LH201 - LH212)."""

from __future__ import annotations

import re
from collections.abc import Set as AbstractSet
from typing import TYPE_CHECKING, Any

from sqlglot import exp

from ..catalog import is_create_table_statement, parse_table_ddl
from ..models import (
    Catalog,
    ColumnInfo,
    Diagnostic,
    ParsedStatement,
    Severity,
    TableSchema,
    format_table_ref,
    normalize_type_family,
)
from ..parser import find_line_in_statement
from ..template_preprocessor import is_template_value
from .base import AuditRule, RuleSpec, make_diagnostic

if TYPE_CHECKING:
    from ..config import DoctorConfig

_COMMON_PARTITION_COLS = {"dt", "ds", "pt", "p_date", "stat_date", "biz_date"}
_INSERT_HEADER_RE = re.compile(
    r"^\s*INSERT\s+(?:OVERWRITE\s+(?:TABLE\s+)?|INTO\s+(?:TABLE\s+)?)([`\w.]+)",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_OVERWRITE_RE = re.compile(
    r"^\s*INSERT\s+OVERWRITE\s+(?:TABLE\s+)?([`\w.]+)",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_OVERWRITE_PART_RE = re.compile(
    r"^\s*INSERT\s+OVERWRITE\s+(?:TABLE\s+)?[`\w.]+\s+PARTITION\s*\(",
    re.IGNORECASE | re.DOTALL,
)
_ALLOWED_ADMIN_COMMANDS = {
    "CREATE",
    "ALTER",
    "DROP",
    "SHOW",
    "USE",
    "SET",
    "SWITCH",
    "DESC",
    "DESCRIBE",
    "EXPLAIN",
    "TRUNCATE",
    "ANALYZE",
    "OPTIMIZE",
    "REFRESH",
    "MSCK",
    "LOAD",
    "EXPORT",
    "SYNC",
    "ADMIN",
    "GRANT",
    "REVOKE",
    "CALL",
    "EXECUTE",
    "COMPACT",
    "KILL",
    "CANCEL",
    "CACHE",
    "UNCACHE",
    "BACKUP",
    "RESTORE",
    "REPAIR",
    "INSTALL",
    "UNINSTALL",
    "STOP",
    "PAUSE",
    "RESUME",
    "ADD",
    "LIST",
    "COPY",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "END",
}
# DDL/DML statements carry schema and lineage semantics, so a hard parse failure (no AST at all) must
# still surface even though their leading keyword is in the admin list above.
_DDL_DML_KEYWORDS = {
    "CREATE",
    "ALTER",
    "DROP",
    "INSERT",
    "SELECT",
    "MERGE",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "WITH",
}
# Paimon system / metadata columns exposed on every table
_SYSTEM_COLUMN_PREFIXES = ("__paimon_",)
_DATE_LITERAL_RE = re.compile(r"\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?(\.\d+)?)?")
_PARSE_LINE_RE = re.compile(r"\bLine\s+(\d+)", re.IGNORECASE)
_DECIMAL_SHAPE_RE = re.compile(r"\w+\s*\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)", re.IGNORECASE)
_INTEGER_DIGITS = {
    "TINYINT": 3,
    "SMALLINT": 5,
    "INT2": 5,
    "INT": 10,
    "INTEGER": 10,
    "INT4": 10,
    "BIGINT": 19,
    "INT8": 19,
    "LARGEINT": 39,
}


def _get_from_clause(select: exp.Select) -> exp.From | None:
    """Compatibility helper for sqlglot (`from_` in 29+, `from` in 25–28)."""
    return select.args.get("from_") or select.args.get("from")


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
    cte_names: AbstractSet[str],
    default_catalog: str | None = None,
    default_database: str | None = None,
) -> tuple[dict[str, TableSchema], list[tuple[str, TableSchema]]]:
    """Map local table aliases/names in a SELECT to Catalog `TableSchema` objects."""
    alias_map: dict[str, TableSchema] = {}
    referenced: list[tuple[str, TableSchema]] = []

    table_nodes: list[exp.Table] = []
    from_clause = _get_from_clause(select)
    if from_clause and isinstance(from_clause.this, exp.Table):
        table_nodes.append(from_clause.this)
    for join in select.args.get("joins") or []:
        if isinstance(join.this, exp.Table):
            table_nodes.append(join.this)

    for tbl in table_nodes:
        raw_name = tbl.name
        if not raw_name:
            continue
        if not tbl.db and not tbl.catalog and raw_name.lower() in cte_names:
            continue
        full_ref = format_table_ref(tbl)
        schema, _, _ = catalog.resolve_in_context(
            full_ref,
            default_catalog=default_catalog,
            default_database=default_database,
        )
        if schema is None:
            continue

        alias = (tbl.alias or raw_name).lower()
        alias_map[alias] = schema
        alias_map.setdefault(raw_name.lower(), schema)
        referenced.append((alias, schema))

    return alias_map, referenced


def _partition_selected_aliases(select: exp.Select) -> set[str]:
    """Aliases/names of tables read with an explicit partition selection (`FROM t PARTITION (p1)`)."""
    tables: list[exp.Table] = []
    from_clause = _get_from_clause(select)
    if from_clause is not None and isinstance(from_clause.this, exp.Table):
        tables.append(from_clause.this)
    for join in select.args.get("joins") or []:
        if isinstance(join.this, exp.Table):
            tables.append(join.this)

    selected: set[str] = set()
    for tbl in tables:
        if tbl.name and tbl.args.get("partition") is not None:
            selected.add(tbl.name.lower())
            if tbl.alias:
                selected.add(tbl.alias.lower())
    return selected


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
            set(config.audit.partition_columns) if config is not None else _COMMON_PARTITION_COLS
        )
        ast_idx = stmt.get_ast_index()
        cte_names = ast_idx.cte_names
        diagnostics: list[Diagnostic] = []
        seen: set[tuple[int, str]] = set()
        arith_types = (exp.Add, exp.Sub, exp.Mul, exp.Div)

        for select in ast_idx.selects:
            alias_map, _ = _resolve_select_tables(
                select,
                catalog,
                cte_names,
                default_catalog=stmt.default_catalog,
                default_database=stmt.default_database,
            )
            for pred in _predicate_roots(select):
                pred_anchor = r"\bWHERE\b" if isinstance(pred, exp.Where) else r"\bON\b"
                pred_min_line = find_line_in_statement(stmt, re.compile(pred_anchor, re.IGNORECASE))
                for node in pred.walk(
                    prune=lambda n, root=pred: (
                        n is not root and isinstance(n, (exp.Subquery, exp.Select, exp.Union))
                    )
                ):
                    is_scalar_func = isinstance(node, exp.Func) and not isinstance(
                        node, (exp.Connector, exp.Predicate, exp.Unary, exp.Paren)
                    )
                    if not (is_scalar_func or isinstance(node, arith_types)):
                        continue
                    for sub in node.walk(
                        prune=lambda n, root=node: (
                            n is not root and isinstance(n, (exp.Subquery, exp.Select, exp.Union))
                        )
                    ):
                        if not isinstance(sub, exp.Column):
                            continue
                        col = sub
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


def _is_meaningful_partition_predicate(col: exp.Column, pred_root: exp.Expression) -> bool:
    """Return False for non-pruning NULL checks such as `dt IS NULL` / `dt IS NOT NULL`."""
    cur = col.parent
    while cur is not None and cur is not pred_root:
        if isinstance(cur, exp.Is):
            return False
        cur = cur.parent
    return True


def _cols_outside_subqueries(expr: exp.Expression | None) -> list[exp.Column]:
    """Return all `exp.Column` nodes in `expr` without descending into subqueries."""
    if expr is None:
        return []
    cols: list[exp.Column] = []
    for node in expr.walk(
        prune=lambda n, root=expr: (
            n is not root and isinstance(n, (exp.Subquery, exp.Select, exp.Union))
        )
    ):
        if isinstance(node, exp.Column) and node.name:
            cols.append(node)
    return cols


def _unwrap_bool_expr(node: exp.Expression | None) -> exp.Expression | None:
    while isinstance(node, (exp.Where, exp.Paren)):
        node = node.this
    return node


def _col_ref_key(
    col: exp.Column,
    alias_map: dict[str, TableSchema],
    referenced: list[tuple[str, TableSchema]],
) -> tuple[str, str] | None:
    """Resolve `col` to canonical `(alias, col_name_lower)` within `referenced`, or None if ambiguous."""
    col_low = col.name.lower() if col.name else ""
    if not col_low:
        return None
    qual = col.table.lower() if col.table else ""
    if qual:
        if qual not in alias_map:
            return None
        for alias, _s in referenced:
            if alias == qual:
                return (alias, col_low)
        for alias, s in referenced:
            if s.name.lower() == qual:
                return (alias, col_low)
        return None

    if len(referenced) == 1:
        return (referenced[0][0], col_low)

    owners = [
        alias for alias, s in referenced if col_low in {p.lower() for p in s.partition_columns}
    ]
    if len(owners) == 1:
        return (owners[0], col_low)
    return None


def _leaf_direct_bound_cols(
    leaf: exp.Expression,
) -> tuple[list[exp.Column], tuple[exp.Column, exp.Column] | None]:
    """Inspect a non-boolean predicate leaf.

    Returns `(directly_bound_cols, optional_eq_column_pair)`:
    - A comparison where one side references column(s) and the other side has NO column references
      (constant, template placeholder, scalar subquery, parameterless function) directly binds
      those columns.
    - A column-to-column `exp.EQ(col_a, col_b)` yields an equivalence pair rather than a direct bound.
    """
    if isinstance(leaf, (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
        lhs = _unwrap_bool_expr(leaf.this)
        rhs = _unwrap_bool_expr(leaf.expression)
        if isinstance(lhs, exp.Column) and isinstance(rhs, exp.Column):
            if isinstance(leaf, exp.EQ) and lhs.name and rhs.name:
                return [], (lhs, rhs)
            return [], None
        lhs_cols = _cols_outside_subqueries(lhs)
        rhs_cols = _cols_outside_subqueries(rhs)
        if lhs_cols and not rhs_cols:
            return lhs_cols, None
        if rhs_cols and not lhs_cols:
            return rhs_cols, None
        return [], None

    if isinstance(leaf, exp.Between):
        target = _unwrap_bool_expr(leaf.this)
        low = leaf.args.get("low")
        high = leaf.args.get("high")
        if not _cols_outside_subqueries(low) and not _cols_outside_subqueries(high):
            return _cols_outside_subqueries(target), None
        return [], None

    if isinstance(leaf, exp.In):
        target = _unwrap_bool_expr(leaf.this)
        other_exprs = [e for e in (leaf.expressions or []) if _cols_outside_subqueries(e)]
        if not other_exprs:
            return _cols_outside_subqueries(target), None
        return [], None

    if isinstance(leaf, (exp.Like, exp.ILike)):
        target = _unwrap_bool_expr(leaf.this)
        pattern = _unwrap_bool_expr(leaf.expression)
        if (
            isinstance(pattern, exp.Literal)
            and pattern.is_string
            and pattern.this
            and not pattern.this.strip("%")
        ):
            return [], None
        if not _cols_outside_subqueries(pattern):
            return _cols_outside_subqueries(target), None
        return [], None

    return [], None


def _predicate_constrains_target(
    expr: exp.Expression | None,
    match_col: Any,
    constrained_refs: set[tuple[str, str]] | None = None,
    resolve_ref: Any = None,
) -> bool:
    """Boolean-algebra aware check whether `expr` constrains a target partition column."""
    node = _unwrap_bool_expr(expr)
    if node is None:
        return False
    if isinstance(node, exp.And):
        return _predicate_constrains_target(
            node.this, match_col, constrained_refs, resolve_ref
        ) or _predicate_constrains_target(node.expression, match_col, constrained_refs, resolve_ref)
    if isinstance(node, exp.Or):
        return _predicate_constrains_target(
            node.this, match_col, constrained_refs, resolve_ref
        ) and _predicate_constrains_target(
            node.expression, match_col, constrained_refs, resolve_ref
        )
    if isinstance(node, (exp.Is, exp.Not)):
        return False

    direct_cols, eq_pair = _leaf_direct_bound_cols(node)
    if any(match_col(col) for col in direct_cols):
        return True
    if eq_pair is not None and constrained_refs and resolve_ref is not None:
        c1, c2 = eq_pair
        r1 = resolve_ref(c1)
        r2 = resolve_ref(c2)
        if match_col(c1) and r2 is not None and r2 in constrained_refs:
            return True
        if match_col(c2) and r1 is not None and r1 in constrained_refs:
            return True
    return False


def _collect_conjunctive_eq_pairs(
    expr: exp.Expression | None,
    pairs: list[tuple[exp.Column, exp.Column]],
) -> None:
    """Collect `col_a = col_b` pairs appearing conjunctively (outside OR/NOT)."""
    node = _unwrap_bool_expr(expr)
    if node is None or isinstance(node, (exp.Or, exp.Not, exp.Is)):
        return
    if isinstance(node, exp.And):
        _collect_conjunctive_eq_pairs(node.this, pairs)
        _collect_conjunctive_eq_pairs(node.expression, pairs)
        return
    _, eq_pair = _leaf_direct_bound_cols(node)
    if eq_pair is not None:
        pairs.append(eq_pair)


def _cte_pushed_partition_cols(
    select: exp.Select,
    all_selects: tuple[exp.Select, ...] | list[exp.Select],
    part_set: set[str],
) -> bool:
    """True if an outer SELECT referencing this CTE applies a partition predicate pushed into it."""
    parent = select.parent
    if isinstance(parent, exp.Union):
        parent = parent.parent
    if not isinstance(parent, exp.CTE):
        return False
    cte_name = (parent.alias_or_name or "").lower()
    if not cte_name:
        return False

    has_star = any(
        isinstance(p, exp.Star) or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star))
        for p in select.expressions
    )
    exposed_to_source: dict[str, set[str]] = {}
    for proj in select.expressions:
        out_name = (proj.alias_or_name or "").lower()
        if not out_name:
            continue
        exposed_to_source.setdefault(out_name, set()).update(
            c.name.lower() for c in proj.find_all(exp.Column) if c.name
        )

    for outer_select in all_selects:
        if outer_select is select:
            continue
        outer_from = _get_from_clause(outer_select)
        outer_tables: list[exp.Table] = []
        if outer_from is not None and isinstance(outer_from.this, exp.Table):
            outer_tables.append(outer_from.this)
        for join in outer_select.args.get("joins") or []:
            if isinstance(join.this, exp.Table):
                outer_tables.append(join.this)

        cte_aliases = {
            (t.alias or t.name).lower()
            for t in outer_tables
            if t.name and not t.db and t.name.lower() == cte_name
        }
        if not cte_aliases:
            continue
        single_source = len(outer_tables) == 1

        def _matches_cte_part(
            col: exp.Column,
            aliases: set[str] = cte_aliases,
            is_single: bool = single_source,
        ) -> bool:
            if not col.name:
                return False
            qual = col.table.lower() if col.table else ""
            if (qual and qual not in aliases) or (not qual and not is_single):
                return False
            col_low = col.name.lower()
            if col_low in exposed_to_source and (exposed_to_source[col_low] & part_set):
                return True
            return bool(has_star and col_low in part_set)

        for pred in _predicate_roots(outer_select):
            if _predicate_constrains_target(pred, _matches_cte_part):
                return True
    return False


def _collect_constrained_refs(
    expr: exp.Expression | None,
    resolve_ref: Any,
) -> set[tuple[str, str]]:
    """Single-pass boolean-algebra extraction of directly constrained `(alias, col)` pairs."""
    node = _unwrap_bool_expr(expr)
    if node is None or isinstance(node, (exp.Is, exp.Not)):
        return set()
    if isinstance(node, exp.And):
        return _collect_constrained_refs(node.this, resolve_ref) | _collect_constrained_refs(
            node.expression, resolve_ref
        )
    if isinstance(node, exp.Or):
        return _collect_constrained_refs(node.this, resolve_ref) & _collect_constrained_refs(
            node.expression, resolve_ref
        )
    direct_cols, _ = _leaf_direct_bound_cols(node)
    out: set[tuple[str, str]] = set()
    for col in direct_cols:
        resolved = resolve_ref(col)
        if resolved is not None:
            out.add(resolved)
    return out


def _has_dynamic_where_placeholder(preds: list[exp.Expression]) -> bool:
    """True if a predicate contains a standalone template placeholder (e.g. `WHERE ${where_cond}`)."""
    for pred in preds:
        for node in pred.walk(
            prune=lambda n, root=pred: (
                n is not root and isinstance(n, (exp.Subquery, exp.Select, exp.Union))
            )
        ):
            if isinstance(node, exp.Literal) and node.this == "__lh_var__":
                parent = node.parent
                while isinstance(parent, exp.Paren):
                    parent = parent.parent
                if isinstance(parent, (exp.Where, exp.And, exp.Or, exp.Join)):
                    return True
    return False


def _analyze_missing_partition_filters(
    stmt: ParsedStatement,
    catalog: Catalog,
) -> tuple[list[Diagnostic], list[dict[str, Any]]]:
    """Analyze partition filters on `stmt`; return `(diagnostics, indeterminate_checks)`."""
    if stmt.expression is None or parse_table_ddl(stmt) is not None:
        return [], []

    ast_idx = stmt.get_ast_index()
    cte_names = ast_idx.cte_names
    diagnostics: list[Diagnostic] = []
    indeterminate: list[dict[str, Any]] = []
    seen: set[str] = set()
    seen_indet: set[str] = set()

    for select in ast_idx.selects:
        alias_map, referenced = _resolve_select_tables(
            select,
            catalog,
            cte_names,
            default_catalog=stmt.default_catalog,
            default_database=stmt.default_database,
        )
        if not referenced:
            continue
        partition_selected = _partition_selected_aliases(select)
        preds = _predicate_roots(select)

        def _resolve_in_select(
            col: exp.Column,
            amap: dict[str, TableSchema] = alias_map,
            refs: list[tuple[str, TableSchema]] = referenced,
        ) -> tuple[str, str] | None:
            return _col_ref_key(col, amap, refs)

        constrained_refs: set[tuple[str, str]] = set()
        for pred in preds:
            constrained_refs.update(_collect_constrained_refs(pred, _resolve_in_select))

        eq_pairs: list[tuple[exp.Column, exp.Column]] = []
        for pred in preds:
            _collect_conjunctive_eq_pairs(pred, eq_pairs)

        eq_key_pairs: list[tuple[tuple[str, str], tuple[str, str]]] = []
        for c1, c2 in eq_pairs:
            k1 = _resolve_in_select(c1)
            k2 = _resolve_in_select(c2)
            if k1 is not None and k2 is not None and k1 != k2:
                eq_key_pairs.append((k1, k2))

        while eq_key_pairs:
            added = False
            for k1, k2 in eq_key_pairs:
                if k1 in constrained_refs and k2 not in constrained_refs:
                    constrained_refs.add(k2)
                    added = True
                elif k2 in constrained_refs and k1 not in constrained_refs:
                    constrained_refs.add(k1)
                    added = True
            if not added:
                break

        has_dynamic_pred = _has_dynamic_where_placeholder(preds)

        for alias, schema in referenced:
            if not schema.partition_columns:
                continue
            part_set = {p.lower() for p in schema.partition_columns}

            has_filter = alias in partition_selected or schema.name.lower() in partition_selected
            if not has_filter:
                has_filter = any((alias, pcol) in constrained_refs for pcol in part_set)

            if not has_filter and _cte_pushed_partition_cols(select, ast_idx.selects, part_set):
                has_filter = True

            if has_filter:
                continue

            dedup_key = schema.full_name.lower()
            line = find_line_in_statement(
                stmt,
                re.compile(rf"\b(?:FROM|JOIN)\s+[`\w.]*{re.escape(schema.name)}\b", re.IGNORECASE),
            )
            if line == stmt.start_line:
                line = find_line_in_statement(stmt, schema.name)

            if has_dynamic_pred:
                if dedup_key not in seen_indet:
                    seen_indet.add(dedup_key)
                    indeterminate.append(
                        {
                            "rule_id": "LH202",
                            "table": schema.full_name,
                            "file_path": stmt.file_path,
                            "line": line,
                            "reason": "Dynamic template predicate placeholder prevents static partition-filter verification.",
                        }
                    )
                continue

            if dedup_key not in seen:
                seen.add(dedup_key)
                parts_str = ", ".join(schema.partition_columns)
                diagnostics.append(
                    make_diagnostic(
                        MissingPartitionFilterRule.spec,
                        stmt,
                        line,
                        f"Partitioned table `{schema.full_name}` (partitioned by `{parts_str}`) is scanned without a partition predicate.",
                        f"Add a filter on `{parts_str}` in `WHERE` (or `JOIN ... ON` for outer-joined tables).",
                    )
                )
    return diagnostics, indeterminate


def detect_indeterminate_lh202(
    stmt: ParsedStatement,
    catalog: Catalog,
) -> list[dict[str, Any]]:
    """Return dynamic-template indeterminate partition check records for `stmt`."""
    _, indet = _analyze_missing_partition_filters(stmt, catalog)
    return indet


def analyze_missing_partition_filters(
    stmt: ParsedStatement,
    catalog: Catalog,
) -> tuple[list[Diagnostic], list[dict[str, Any]]]:
    """Public single-pass LH202 analysis returning `(diagnostics, indeterminate_checks)`."""
    return _analyze_missing_partition_filters(stmt, catalog)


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
        diagnostics, _ = _analyze_missing_partition_filters(stmt, catalog)
        return diagnostics


class ImplicitTypeCastRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH203",
        severity=Severity.CRITICAL,
        title="Implicit type cast in JOIN/WHERE comparison",
        description="Comparing incompatible column or literal types can force runtime casts and break colocate joins.",
    )

    def _check_col_vs_expr(
        self,
        stmt: ParsedStatement,
        cmp_node: exp.Expression,
        left: exp.Expression | None,
        right: exp.Expression | None,
        alias_map: dict[str, TableSchema],
        seen: set[tuple[int, str]],
        diagnostics: list[Diagnostic],
        *,
        allow_col_pair: bool = True,
    ) -> None:
        if not isinstance(left, exp.Column) or right is None:
            return
        l_schema, l_col = _resolve_column_schema(left, alias_map)
        if l_schema is None or l_col is None:
            return
        if isinstance(right, exp.Column):
            if not allow_col_pair:
                return
            r_schema, r_col = _resolve_column_schema(right, alias_map)
            if r_schema is None or r_col is None:
                return
            right_family = r_col.normalized_type
            right_desc = f"`{r_schema.name}.{r_col.name}` ({r_col.data_type})"
            suggestion = f"Align column types in DDL or explicitly `CAST({left.sql()} AS {r_col.data_type})` before joining."
        else:
            literal = right.this if isinstance(right, exp.Neg) else right
            if not isinstance(literal, (exp.Literal, exp.Boolean)):
                return
            if isinstance(literal, exp.Literal) and literal.is_string:
                if is_template_value(literal.this):
                    return
                right_family = (
                    _infer_expr_type_family(literal, alias_map)
                    if l_col.normalized_type in {"DATE", "TIMESTAMP"}
                    else "STRING"
                )
            else:
                right_family = _infer_expr_type_family(literal, alias_map)
            right_desc = f"`{right.sql()}` ({right_family} literal)"
            suggestion = (
                f"Compare `{l_col.name}` with a {l_col.data_type} value or use an explicit cast."
            )
        if _are_incompatible_types(l_col.normalized_type, right_family):
            cmp_sql = cmp_node.sql()
            line = find_line_in_statement(stmt, cmp_sql)
            key = (line, cmp_sql)
            if key in seen:
                return
            seen.add(key)
            diagnostics.append(
                make_diagnostic(
                    self.spec,
                    stmt,
                    line,
                    (
                        f"Implicit cast in `{cmp_sql}`: "
                        f"`{l_schema.name}.{l_col.name}` ({l_col.data_type}) vs "
                        f"{right_desc}."
                    ),
                    suggestion,
                )
            )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None or parse_table_ddl(stmt) is not None:
            return []

        ast_idx = stmt.get_ast_index()
        cte_names = ast_idx.cte_names
        diagnostics: list[Diagnostic] = []
        seen: set[tuple[int, str]] = set()
        comparisons = (exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
        col_pair_ops = (exp.EQ, exp.NEQ, exp.NullSafeEQ)

        for select in ast_idx.selects:
            alias_map, _ = _resolve_select_tables(
                select,
                catalog,
                cte_names,
                default_catalog=stmt.default_catalog,
                default_database=stmt.default_database,
            )
            if not alias_map:
                continue

            lh203_preds = [*_predicate_roots(select)]
            having = select.args.get("having")
            if having is not None:
                lh203_preds.append(having)

            for pred in lh203_preds:
                for cmp_node in pred.walk(
                    prune=lambda node, root=pred: node is not root and isinstance(node, exp.Query)
                ):
                    if isinstance(cmp_node, comparisons):
                        left = _unwrap_bool_expr(cmp_node.left)
                        right = _unwrap_bool_expr(cmp_node.right)
                        if not isinstance(left, exp.Column):
                            left, right = right, left
                        self._check_col_vs_expr(
                            stmt,
                            cmp_node,
                            left,
                            right,
                            alias_map,
                            seen,
                            diagnostics,
                            allow_col_pair=isinstance(cmp_node, col_pair_ops),
                        )
                    elif isinstance(cmp_node, exp.In):
                        left = _unwrap_bool_expr(cmp_node.this)
                        if isinstance(left, exp.Column):
                            for item in cmp_node.expressions:
                                self._check_col_vs_expr(
                                    stmt,
                                    cmp_node,
                                    left,
                                    _unwrap_bool_expr(item),
                                    alias_map,
                                    seen,
                                    diagnostics,
                                    allow_col_pair=True,
                                )
                    elif isinstance(cmp_node, exp.Between):
                        left = _unwrap_bool_expr(cmp_node.this)
                        if isinstance(left, exp.Column):
                            for bound_key in ("low", "high"):
                                bound = _unwrap_bool_expr(cmp_node.args.get(bound_key))
                                self._check_col_vs_expr(
                                    stmt,
                                    cmp_node,
                                    left,
                                    bound,
                                    alias_map,
                                    seen,
                                    diagnostics,
                                    allow_col_pair=False,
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
        skip_cte_star = config is not None and config.audit.allow_cte_select_star
        for select in stmt.get_ast_index().selects:
            if skip_cte_star:
                parent = select.parent
                if isinstance(parent, exp.Union):
                    parent = parent.parent
                if isinstance(parent, exp.CTE):
                    continue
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
            target_name = (
                stmt.expression.this.name
                if isinstance(stmt.expression.this, exp.Table)
                else "target_table"
            )
        else:
            # Fallback check if parsed as Command
            rest = stmt.sql[header.end() :].lstrip()
            if rest.startswith("("):
                return []
            target_name = header.group(1)

        line = find_line_in_statement(stmt, re.compile(r"\bINSERT\b", re.IGNORECASE))
        return [
            make_diagnostic(
                self.spec,
                stmt,
                line,
                f"INSERT into `{target_name}` omits explicit target column list.",
                f"Specify target columns explicitly: `INSERT ... {target_name} (col1, col2, ...) SELECT ...`.",
            )
        ]


def _table_qualifiers(node: exp.Expression | None) -> set[str]:
    """Lower-cased `{name, alias}` qualifiers of a FROM/JOIN table or subquery node."""
    if isinstance(node, exp.Alias):
        node = node.this
    if isinstance(node, exp.Subquery):
        return {node.alias.lower()} if node.alias else set()
    if not isinstance(node, exp.Table) or not node.name:
        return set()
    quals = {node.name.lower()}
    if node.alias:
        quals.add(node.alias.lower())
    return quals


def _join_constrained_by_where(select: exp.Select, join: exp.Join) -> bool:
    """True when WHERE compares a column of `join`'s table with a column of another FROM/JOIN table.

    `FROM a JOIN b WHERE a.id = b.id` (and the equivalent comma join / `CROSS JOIN ... WHERE`) is a
    regular inner join in Doris/StarRocks/Hive SQL, not a Cartesian product.
    """
    right = _table_qualifiers(join.this)
    if not right:
        return False
    others: set[str] = set()
    from_clause = _get_from_clause(select)
    if from_clause is not None:
        others |= _table_qualifiers(from_clause.this)
    for other in select.args.get("joins") or []:
        if other is not join:
            others |= _table_qualifiers(other.this)
    others -= right
    if not others:
        return False

    where = select.args.get("where")
    if where is None:
        return False
    for cmp_node in where.find_all((exp.EQ, exp.NullSafeEQ)):
        left, right_node = cmp_node.left, cmp_node.right
        if not (isinstance(left, exp.Column) and isinstance(right_node, exp.Column)):
            continue
        left_q, right_q = left.table.lower(), right_node.table.lower()
        if (left_q in right and right_q in others) or (right_q in right and left_q in others):
            return True
    return False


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
        for select in stmt.get_ast_index().selects:
            for join in select.args.get("joins") or []:
                on_expr = join.args.get("on")
                using_expr = join.args.get("using")
                is_cross = (join.kind or "").upper() == "CROSS"
                trivial_on = False
                if (
                    isinstance(on_expr, exp.EQ)
                    and isinstance(on_expr.left, exp.Literal)
                    and isinstance(on_expr.right, exp.Literal)
                ):
                    trivial_on = on_expr.left.sql() == on_expr.right.sql()
                elif isinstance(on_expr, exp.Boolean) and on_expr.this is True:
                    trivial_on = True

                if (on_expr is None and using_expr is None) or is_cross or trivial_on:
                    if _join_constrained_by_where(select, join):
                        continue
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
        elif isinstance(stmt.expression, exp.Insert) and isinstance(
            stmt.expression.expression, exp.Select
        ):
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

        ast_idx = stmt.get_ast_index()
        if not ast_idx.has_distinct_count:
            return []

        diagnostics: list[Diagnostic] = []
        for select in ast_idx.selects:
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
        for like_node in stmt.get_ast_index().likes:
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


class SqlParseErrorRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH001",
        severity=Severity.CRITICAL,
        title="SQL syntax / parse error",
        description="Statements that fail SQL parsing or start with unrecognized keywords should not silently pass CI.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if not stmt.sql or is_create_table_statement(stmt):
            return []

        kw_m = re.match(r"^\s*([A-Za-z_]+)", stmt.sanitized_sql or stmt.sql)
        lead_kw = kw_m.group(1).upper() if kw_m else ""
        # Utility statements (`REFRESH MATERIALIZED VIEW ... INCREMENTAL FALLBACK`, `COPY INTO ...`,
        # `ALTER TABLE t COMPACT`, ...) have no audit rules; their engine-specific syntax must not fail CI.
        is_utility = lead_kw in _ALLOWED_ADMIN_COMMANDS and lead_kw not in _DDL_DML_KEYWORDS

        is_broken = False
        if stmt.expression is None:
            is_broken = not is_utility
        elif isinstance(stmt.expression, exp.Command) and lead_kw not in _ALLOWED_ADMIN_COMMANDS:
            is_broken = True

        if not is_broken:
            return []

        line = stmt.start_line
        err_summary = "Unrecognized or malformed SQL statement."
        if stmt.parse_error:
            first_line = stmt.parse_error.splitlines()[0].strip()
            err_summary = first_line
            m = _PARSE_LINE_RE.search(stmt.parse_error)
            if m:
                rel_line = int(m.group(1))
                line = max(stmt.start_line, min(stmt.end_line, stmt.start_line + rel_line - 1))

        return [
            make_diagnostic(
                self.spec,
                stmt,
                line,
                f"SQL parse failed ({stmt.dialect}): {err_summary}",
                "Fix the SQL syntax error or typo before running or merging.",
            )
        ]


def _has_unknown_source(
    select: exp.Select,
    catalog: Catalog,
    cte_names: AbstractSet[str],
    default_catalog: str | None = None,
    default_database: str | None = None,
) -> bool:
    sources: list[exp.Expression] = []
    from_clause = _get_from_clause(select)
    if from_clause is not None:
        if from_clause.this is not None:
            sources.append(from_clause.this)
        sources.extend(from_clause.expressions or [])
    for join in select.args.get("joins") or []:
        if join.this is not None:
            sources.append(join.this)

    for src in sources:
        if not isinstance(src, exp.Table) or not src.name:
            return True
        if not src.db and not src.catalog and src.name.lower() in cte_names:
            return True
        full_ref = format_table_ref(src)
        schema, _, _ = catalog.resolve_in_context(
            full_ref,
            default_catalog=default_catalog,
            default_database=default_database,
        )
        if schema is None or not schema.columns:
            return True
    return False


def _is_alias_allowed_context(col: exp.Column, stop_at: exp.Select) -> bool:
    cur = col.parent
    while cur is not None and cur is not stop_at:
        if isinstance(cur, (exp.Order, exp.Group, exp.Having)):
            return True
        cur = cur.parent
    return False


def _is_lambda_param(col: exp.Column, stop_at: exp.Select) -> bool:
    if col.table:
        return False
    cur = col.parent
    while cur is not None and cur is not stop_at:
        if isinstance(cur, exp.Lambda):
            param_names = {p.name.lower() for p in cur.expressions if hasattr(p, "name") and p.name}
            if col.name.lower() in param_names:
                return True
        cur = cur.parent
    return False


def _collect_lateral_aliases(select: exp.Select) -> tuple[set[str], set[str]]:
    """Return `(table_aliases, column_aliases)` exposed by LATERAL VIEW clauses on `select`."""
    tbl_aliases: set[str] = set()
    col_aliases: set[str] = set()
    laterals: list[exp.Lateral] = list(select.args.get("laterals") or [])
    for join in select.args.get("joins") or []:
        if isinstance(join.this, exp.Lateral):
            laterals.append(join.this)
    for lat in laterals:
        if not isinstance(lat, exp.Lateral):
            continue
        ta = lat.args.get("alias")
        if isinstance(ta, exp.TableAlias):
            if ta.this and getattr(ta.this, "name", ""):
                tbl_aliases.add(ta.this.name.lower())
            for c in ta.expressions or ta.args.get("columns") or []:
                if getattr(c, "name", ""):
                    col_aliases.add(c.name.lower())
    return tbl_aliases, col_aliases


_FLINK_WINDOW_COLS = {"window_start", "window_end", "window_time"}
_FLINK_TVF_SQL_RE = re.compile(r"\b(?:TUMBLE|HOP|CUMULATE)\s*\(", re.IGNORECASE)


class UnknownColumnRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH210",
        severity=Severity.CRITICAL,
        title="Unknown column reference",
        description="Column references must exist on resolved catalog tables.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None or parse_table_ddl(stmt) is not None:
            return []

        ast_idx = stmt.get_ast_index()
        cte_names = ast_idx.cte_names
        is_flink_tvf = bool(_FLINK_TVF_SQL_RE.search(stmt.sql))
        diagnostics: list[Diagnostic] = []
        seen: set[tuple[int, str]] = set()

        for select in ast_idx.selects:
            alias_map, _ = _resolve_select_tables(
                select,
                catalog,
                cte_names,
                default_catalog=stmt.default_catalog,
                default_database=stmt.default_database,
            )
            if not alias_map:
                continue

            unknown_src = _has_unknown_source(
                select,
                catalog,
                cte_names,
                default_catalog=stmt.default_catalog,
                default_database=stmt.default_database,
            )
            output_aliases = {proj.alias.lower() for proj in select.expressions if proj.alias}
            lat_tables, lat_cols = _collect_lateral_aliases(select)

            for node in ast_idx.columns_by_select.get(id(select), ()):
                if isinstance(node.this, exp.Star) or not node.name:
                    continue
                if node.name.lower().startswith(_SYSTEM_COLUMN_PREFIXES):
                    continue
                if isinstance(node.parent, exp.Partition) and isinstance(
                    node.parent.parent, exp.Table
                ):
                    continue  # partition selection (`FROM t PARTITION (p1)`), not a column reference
                if _is_lambda_param(node, select):
                    continue

                qualifier = node.table.lower() if node.table else ""
                if qualifier:
                    if qualifier in lat_tables:
                        continue
                    schema = alias_map.get(qualifier)
                    if schema is None or not schema.columns:
                        continue
                    if schema.get_column(node.name) is None:
                        line = find_line_in_statement(stmt, node.sql())
                        key = (line, node.sql().lower())
                        if key in seen:
                            continue
                        seen.add(key)
                        diagnostics.append(
                            make_diagnostic(
                                self.spec,
                                stmt,
                                line,
                                f"Column `{node.name}` does not exist on table `{schema.name}`.",
                                f"Verify `{schema.name}` columns in DDL (found: {', '.join(list(schema.columns)[:8])}).",
                            )
                        )
                    continue

                if unknown_src:
                    continue
                if node.name.lower() in lat_cols:
                    continue
                if is_flink_tvf and node.name.lower() in _FLINK_WINDOW_COLS:
                    continue
                if node.name.lower() in output_aliases and _is_alias_allowed_context(node, select):
                    continue

                unique_tables = {s.full_name.lower(): s for s in alias_map.values()}.values()
                if any(s.get_column(node.name) is not None for s in unique_tables):
                    continue

                table_names = ", ".join(sorted({s.name for s in unique_tables}))
                line = find_line_in_statement(stmt, node.name)
                key = (line, node.name.lower())
                if key in seen:
                    continue
                seen.add(key)
                diagnostics.append(
                    make_diagnostic(
                        self.spec,
                        stmt,
                        line,
                        f"Column `{node.name}` does not exist on source table(s): {table_names}.",
                        "Fix the column typo or update the upstream table DDL.",
                    )
                )

        return diagnostics


def _infer_expr_type_family(
    node: exp.Expression,
    alias_map: dict[str, TableSchema],
) -> str:
    if isinstance(node, exp.Alias):
        node = node.this
    if isinstance(node, (exp.Cast, exp.TryCast)) and node.to is not None:
        return normalize_type_family(node.to.sql())
    if isinstance(node, exp.Count):
        return "INT"
    if isinstance(node, exp.Avg):
        return "DECIMAL"
    if isinstance(node, (exp.Sum, exp.Min, exp.Max)) and node.this is not None:
        return _infer_expr_type_family(node.this, alias_map)
    if isinstance(node, exp.Boolean):
        return "BOOLEAN"
    if isinstance(node, exp.Literal):
        if node.is_string:
            text = str(node.this).strip()
            if is_template_value(text):
                return "UNKNOWN"
            if _DATE_LITERAL_RE.fullmatch(text):
                return "DATE" if len(text) == 10 else "TIMESTAMP"
            return "STRING"
        if node.is_int:
            return "INT"
        if node.is_number:
            return "DECIMAL"
    if isinstance(node, exp.Column):
        _, col_info = _resolve_column_schema(node, alias_map)
        return col_info.normalized_type if col_info is not None else "UNKNOWN"
    return "UNKNOWN"


def _declared_projection_type(node: exp.Expression, alias_map: dict[str, TableSchema]) -> str:
    node = node.this if isinstance(node, exp.Alias) else node
    if isinstance(node, (exp.Cast, exp.TryCast)) and node.to is not None:
        return node.to.sql()
    if isinstance(node, exp.Column):
        _, column = _resolve_column_schema(node, alias_map)
        if column is not None:
            return column.data_type
    return ""


def _risks_numeric_loss(source: str, target: str, source_family: str, target_family: str) -> bool:
    if not source or not target:
        return False
    source_digits = _INTEGER_DIGITS.get(source.split("(", 1)[0].strip().upper())
    target_digits = _INTEGER_DIGITS.get(target.split("(", 1)[0].strip().upper())
    if target_family == "INT":
        if source_family in {"DECIMAL", "FLOAT"}:
            return True
        return (
            source_digits is not None
            and target_digits is not None
            and source_digits > target_digits
        )
    if target_family != "DECIMAL":
        return False
    target_shape = _DECIMAL_SHAPE_RE.fullmatch(target)
    if target_shape is None:
        return False
    target_scale = int(target_shape[2] or 0)
    target_integral_digits = int(target_shape[1]) - target_scale
    if source_digits is not None:
        return source_digits > target_integral_digits
    source_shape = _DECIMAL_SHAPE_RE.fullmatch(source) if source_family == "DECIMAL" else None
    if source_shape is None:
        return False
    source_scale = int(source_shape[2] or 0)
    return (
        source_scale > target_scale or int(source_shape[1]) - source_scale > target_integral_digits
    )


def _static_partition_columns(tbl_node: exp.Table) -> set[str]:
    """Columns bound statically in `INSERT ... PARTITION (dt = '2024-01-01')`.

    Hive/Spark/Flink/Paimon static-partition inserts never list these columns in the SELECT projection.
    """
    partition = tbl_node.args.get("partition")
    if partition is None or not hasattr(partition, "expressions"):
        return set()
    names: set[str] = set()
    for sub in partition.expressions:
        if isinstance(sub, exp.EQ) and isinstance(sub.this, exp.Column) and sub.this.name:
            names.add(sub.this.name.lower())
    return names


def _collect_union_selects(expr: exp.Expression | None) -> list[exp.Select]:
    """Flatten `SELECT` or nested `UNION` trees into ordered branch `exp.Select` nodes."""
    branches: list[exp.Select] = []
    stack: list[exp.Expression | None] = [expr]
    while stack:
        cur = stack.pop()
        while isinstance(cur, exp.Subquery):
            cur = cur.this
        if isinstance(cur, exp.Select):
            branches.append(cur)
        elif isinstance(cur, exp.Union):
            stack.append(cur.expression)
            stack.append(cur.this)
    return branches


def _expand_select_projections(
    select: exp.Select,
    alias_map: dict[str, TableSchema],
    referenced: list[tuple[str, TableSchema]],
    unknown_src: bool,
) -> list[tuple[str, str, str, exp.Expression]] | None:
    """Expand projections into `(name, type_family, declared_type, expr_node)`.

    Returns `None` if any star refers to an unknown/CTE source whose column count cannot be known.
    """
    expanded: list[tuple[str, str, str, exp.Expression]] = []
    for proj in select.expressions:
        if isinstance(proj, exp.Star):
            if unknown_src or not referenced:
                return None
            for _, schema in referenced:
                if not schema.columns:
                    return None
                for col in schema.columns.values():
                    expanded.append((col.name, col.normalized_type, col.data_type, proj))
        elif isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star):
            qual = proj.table.lower() if proj.table else ""
            if not qual:
                if unknown_src or not referenced:
                    return None
                for _, schema in referenced:
                    if not schema.columns:
                        return None
                    for col in schema.columns.values():
                        expanded.append((col.name, col.normalized_type, col.data_type, proj))
            else:
                schema = alias_map.get(qual)
                if schema is None or not schema.columns:
                    return None
                for col in schema.columns.values():
                    expanded.append((col.name, col.normalized_type, col.data_type, proj))
        else:
            raw_type = _declared_projection_type(proj, alias_map)
            family = (
                normalize_type_family(raw_type)
                if raw_type
                else _infer_expr_type_family(proj, alias_map)
            )
            expanded.append((proj.alias_or_name or "", family, raw_type, proj))
    return expanded


class InsertColumnMismatchRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH211",
        severity=Severity.CRITICAL,
        title="INSERT column / type mismatch",
        description="INSERT target columns must exist on the target table and match SELECT projections in count and type family.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if not isinstance(stmt.expression, exp.Insert):
            return []

        explicit_cols: list[str] | None = None
        if isinstance(stmt.expression.this, exp.Schema):
            tbl_node = stmt.expression.this.this
            explicit_cols = [
                c.name for c in stmt.expression.this.expressions if hasattr(c, "name") and c.name
            ]
        elif isinstance(stmt.expression.this, exp.Table):
            tbl_node = stmt.expression.this
        else:
            return []

        if not isinstance(tbl_node, exp.Table) or not tbl_node.name:
            return []

        full_ref = format_table_ref(tbl_node)
        target_schema, _, _ = catalog.resolve_in_context(
            full_ref,
            default_catalog=stmt.default_catalog,
            default_database=stmt.default_database,
        )
        diagnostics: list[Diagnostic] = []

        if target_schema is not None and target_schema.columns and explicit_cols:
            for col_name in explicit_cols:
                if target_schema.get_column(col_name) is None:
                    line = find_line_in_statement(stmt, col_name)
                    diagnostics.append(
                        make_diagnostic(
                            self.spec,
                            stmt,
                            line,
                            f"INSERT target column `{col_name}` does not exist on table `{target_schema.name}`.",
                            f"Remove `{col_name}` or add it to `{target_schema.name}` DDL.",
                        )
                    )

        expected_cols = (
            explicit_cols
            if explicit_cols is not None
            else (list(target_schema.columns.keys()) if target_schema else [])
        )
        if explicit_cols is None and isinstance(tbl_node, exp.Table):
            static_parts = _static_partition_columns(tbl_node)
            if static_parts:
                expected_cols = [c for c in expected_cols if c.lower() not in static_parts]
        query_expr = stmt.expression.expression
        branches = _collect_union_selects(query_expr)

        if not branches or (not expected_cols and len(branches) < 2):
            return diagnostics

        cte_names = stmt.get_ast_index().cte_names
        count_mismatch_reported = False
        seen_type_mismatch: set[tuple[int, str]] = set()
        first_union_count: tuple[int, int] | None = None

        for b_idx, branch in enumerate(branches, start=1):
            alias_map, referenced = _resolve_select_tables(
                branch,
                catalog,
                cte_names,
                default_catalog=stmt.default_catalog,
                default_database=stmt.default_database,
            )
            unknown_src = _has_unknown_source(
                branch,
                catalog,
                cte_names,
                default_catalog=stmt.default_catalog,
                default_database=stmt.default_database,
            )
            expanded = _expand_select_projections(branch, alias_map, referenced, unknown_src)
            if expanded is None:
                continue

            if not expected_cols:
                if first_union_count is None:
                    first_union_count = (b_idx, len(expanded))
                elif len(expanded) != first_union_count[1]:
                    first_branch, first_count = first_union_count
                    diagnostics.append(
                        make_diagnostic(
                            self.spec,
                            stmt,
                            stmt.start_line,
                            f"UNION column count mismatch for `{tbl_node.name}`: branch #{first_branch} produces "
                            f"{first_count} column(s), branch #{b_idx} produces {len(expanded)}.",
                            "Align the SELECT projection lists across UNION branches.",
                        )
                    )
                    break
                continue

            if len(expanded) != len(expected_cols):
                if not count_mismatch_reported:
                    count_mismatch_reported = True
                    branch_note = f" (UNION branch #{b_idx})" if len(branches) > 1 else ""
                    diagnostics.append(
                        make_diagnostic(
                            self.spec,
                            stmt,
                            stmt.start_line,
                            (
                                f"INSERT column count mismatch for `{tbl_node.name}`{branch_note}: "
                                f"target expects {len(expected_cols)} column(s), SELECT produces {len(expanded)}."
                            ),
                            "Align the SELECT projection list with the INSERT target columns.",
                        )
                    )
                continue

            if target_schema is None or not target_schema.columns:
                continue

            for idx, (tgt_name, (src_name, src_family, src_type, proj)) in enumerate(
                zip(expected_cols, expanded, strict=True), start=1
            ):
                tgt_col = target_schema.get_column(tgt_name)
                if tgt_col is None or tgt_col.normalized_type == "UNKNOWN":
                    continue
                mismatch = _are_incompatible_types(src_family, tgt_col.normalized_type)
                lossy = _risks_numeric_loss(
                    src_type, tgt_col.data_type, src_family, tgt_col.normalized_type
                )
                if mismatch or lossy:
                    proj_sql = proj.sql()
                    line = find_line_in_statement(stmt, proj_sql)
                    src_desc = (
                        f"`{src_name}` from `{proj_sql}`"
                        if proj_sql == "*" or proj_sql.endswith(".*")
                        else f"`{proj_sql}`"
                    )
                    dedup_key = (idx, tgt_col.name.lower())
                    if dedup_key in seen_type_mismatch:
                        continue
                    seen_type_mismatch.add(dedup_key)
                    diag = make_diagnostic(
                        self.spec,
                        stmt,
                        line,
                        (
                            f"Positional type mismatch at column #{idx} (`{target_schema.name}.{tgt_col.name}` "
                            f"expects {tgt_col.data_type}, got {src_type or src_family} from {src_desc})."
                        ),
                        f"Check column order or explicitly `CAST({src_name or proj_sql} AS {tgt_col.data_type})`.",
                    )
                    diag.severity = Severity.WARNING
                    diagnostics.append(diag)

        return diagnostics


class UnpartitionedInsertOverwriteRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH212",
        severity=Severity.WARNING,
        title="Full-table INSERT OVERWRITE without PARTITION clause",
        description="Running INSERT OVERWRITE on a partitioned table without specifying PARTITION(...) replaces all historical partitions.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        sql = stmt.sanitized_sql or stmt.sql
        is_overwrite = bool(_INSERT_OVERWRITE_RE.match(sql))
        if isinstance(stmt.expression, exp.Insert) and stmt.expression.args.get("overwrite"):
            is_overwrite = True
        if not is_overwrite:
            return []

        target_name = ""
        has_partition_clause = bool(_INSERT_OVERWRITE_PART_RE.match(sql))
        if isinstance(stmt.expression, exp.Insert):
            tbl_node = (
                stmt.expression.this.this
                if isinstance(stmt.expression.this, exp.Schema)
                else stmt.expression.this
            )
            if isinstance(tbl_node, exp.Table) and tbl_node.name:
                target_name = format_table_ref(tbl_node)
            if stmt.expression.args.get("partition"):
                has_partition_clause = True
        else:
            hdr = _INSERT_OVERWRITE_RE.match(sql)
            if hdr:
                target_name = hdr.group(1)

        if not target_name or has_partition_clause:
            return []

        schema, _, _ = catalog.resolve_in_context(
            target_name,
            default_catalog=stmt.default_catalog,
            default_database=stmt.default_database,
        )
        if schema is None or not schema.partition_columns:
            return []

        part_col = schema.partition_columns[0]
        return [
            make_diagnostic(
                self.spec,
                stmt,
                stmt.start_line,
                f"`INSERT OVERWRITE` into partitioned table `{schema.name}` omits `PARTITION (...)`, risking full-table history wipe.",
                f"Specify target partition (`INSERT OVERWRITE TABLE {schema.name} PARTITION (...)`) or use `INSERT INTO` for incremental loads on `{part_col}`.",
            )
        ]


DML_RULES: list[AuditRule] = [
    SqlParseErrorRule(),
    PartitionPruningDisabledRule(),
    MissingPartitionFilterRule(),
    ImplicitTypeCastRule(),
    SelectStarRule(),
    InsertWithoutColumnListRule(),
    UnconstrainedJoinRule(),
    OrderByWithoutLimitRule(),
    MultipleCountDistinctRule(),
    LeadingWildcardLikeRule(),
    UnknownColumnRule(),
    InsertColumnMismatchRule(),
    UnpartitionedInsertOverwriteRule(),
]
