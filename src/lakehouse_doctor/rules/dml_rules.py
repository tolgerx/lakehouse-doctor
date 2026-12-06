"""Schema-aware DML and SQL syntax/semantic audit rules (LH001, LH201 - LH213)."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable, Iterator
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from sqlglot import exp

from ..catalog import is_create_table_statement
from ..config import DEFAULT_PARTITION_COLUMNS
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
from ..template_preprocessor import is_template_value
from .base import AuditRule, RuleSpec, find_line_in_statement, make_diagnostic

if TYPE_CHECKING:
    from ..config import DoctorConfig

_COMMON_PARTITION_COLS = frozenset(DEFAULT_PARTITION_COLUMNS)
_INSERT_HEADER_RE = re.compile(
    r"^\s*INSERT\s+(?:OVERWRITE\s+(?:TABLE\s+)?|INTO\s+(?:TABLE\s+)?)([`\w.]+)",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_OVERWRITE_RE = re.compile(
    r"^\s*INSERT\s+OVERWRITE\s+(?:TABLE\s+)?([`\w.]+)", re.IGNORECASE | re.DOTALL,
)
_INSERT_OVERWRITE_PART_RE = re.compile(
    r"^\s*INSERT\s+OVERWRITE\s+(?:TABLE\s+)?[`\w.]+\s+PARTITION\s*\(", re.IGNORECASE | re.DOTALL,
)
_ALLOWED_ADMIN_COMMANDS = {
    "SHOW", "USE", "SET", "SWITCH", "DESC", "DESCRIBE", "EXPLAIN", "TRUNCATE", "ANALYZE",
    "OPTIMIZE", "REFRESH", "MSCK", "LOAD", "EXPORT", "SYNC", "ADMIN", "GRANT", "REVOKE", "CALL",
    "EXECUTE", "COMPACT", "KILL", "CANCEL", "CACHE", "UNCACHE", "BACKUP", "RESTORE", "REPAIR",
    "INSTALL", "UNINSTALL", "STOP", "PAUSE", "RESUME", "ADD", "LIST", "COPY", "BEGIN", "COMMIT",
    "ROLLBACK", "END",
}
# Broken DDL/DML statements still carry audit significance if SQLGlot falls back to Command.
_DDL_DML_KEYWORDS = {
    "CREATE", "ALTER", "DROP", "INSERT", "SELECT", "MERGE", "UPDATE", "DELETE", "REPLACE", "WITH",
}
# Paimon system / metadata columns exposed on every table
_SYSTEM_COLUMN_PREFIXES = ("__paimon_",)
_DATE_LITERAL_RE = re.compile(r"\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?(\.\d+)?)?")
_PARSE_LINE_RE = re.compile(r"\bLine\s+(\d+)", re.IGNORECASE)
_DECIMAL_SHAPE_RE = re.compile(r"\w+\s*\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)", re.IGNORECASE)
_STRING_LENGTH_RE = re.compile(r"N?(?:VAR)?CHAR\s*\(\s*([0-9]+)\s*\)", re.IGNORECASE)
_INSERT_RE = re.compile(r"\bINSERT\b", re.IGNORECASE)
_COUNT_RE = re.compile(r"\bCOUNT\b", re.IGNORECASE)
_WHERE_RE = re.compile(r"\bWHERE\b", re.IGNORECASE)
_ON_RE = re.compile(r"\bON\b", re.IGNORECASE)
_TABLE_IDENT = r'(?:[\w$]+|[\x60"][^\x60"]+[\x60"])'
_FROM_JOIN_RE = re.compile(
    rf"\b(?:FROM|JOIN)\s+({_TABLE_IDENT}(?:\s*\.\s*{_TABLE_IDENT})*)", re.IGNORECASE
)
_LEADING_KEYWORD_RE = re.compile(r"^\s*([A-Za-z_]+)")
_ALTER_UTILITY_RE = re.compile(
    rf"^\s*ALTER\s+TABLE\s+{_TABLE_IDENT}(?:\s*\.\s*{_TABLE_IDENT})*\s+"
    r"(?:COMPACT\b|DROP\s+(?:TEMPORARY\s+)?PARTITION\s+\S)",
    re.IGNORECASE,
)
_DESTRUCTIVE_HEADER_RE = re.compile(
    r"^\s*(?:TRUNCATE\s+TABLE|DROP\s+(?:TABLE|DATABASE|SCHEMA))\b", re.IGNORECASE
)
_DROP_KINDS = {"TABLE", "DATABASE", "SCHEMA"}
_WRAPPING_ARITHMETIC = (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.DPipe, exp.Neg)

_INTEGER_DIGITS = {
    "TINYINT": 3, "SMALLINT": 5, "INT2": 5, "INT": 10, "INTEGER": 10, "INT4": 10, "BIGINT": 19,
    "INT8": 19, "LARGEINT": 39,
}

_INTEGER_BITS = {
    "TINYINT": 8, "BYTEINT": 8, "SMALLINT": 16, "SHORT": 16, "INT2": 16, "INT": 32, "INTEGER": 32,
    "INT4": 32, "BIGINT": 64, "LONG": 64, "INT8": 64, "LARGEINT": 128, "UNSIGNED": 64,
}


def _get_from_clause(select: exp.Select) -> exp.From | None:
    """Compatibility helper for sqlglot (`from_` in 29+, `from` in 25–28)."""
    return select.args.get("from_") or select.args.get("from")


def _iter_select_sources(select: exp.Select) -> Iterator[tuple[exp.Expression, exp.Join | None]]:
    from_clause = _get_from_clause(select)
    if from_clause is not None:
        if from_clause.this is not None:
            yield from_clause.this, None
        for source in from_clause.expressions:
            yield source, None
    for join in select.args.get("joins") or ():
        if join.this is not None:
            yield join.this, join


def _walk_in_scope(root: exp.Expression) -> Iterator[exp.Expression]:
    return root.walk(prune=lambda node: node is not root and isinstance(node, exp.Query))


def _enclosing_cte(select: exp.Select) -> exp.CTE | None:
    parent = select.parent
    while isinstance(parent, (exp.SetOperation, exp.Subquery)):
        parent = parent.parent
    return parent if isinstance(parent, exp.CTE) else None


def _extract_insert_target(insert: exp.Insert) -> tuple[exp.Table | None, list[str] | None]:
    target = insert.this
    columns = None
    if isinstance(target, exp.Schema):
        columns = [column.name for column in target.expressions if column.name]
        target = target.this
    return (target if isinstance(target, exp.Table) and target.name else None), columns


def visible_cte(table: exp.Table) -> exp.CTE | None:
    if table.db or table.catalog:
        return None
    name = table.name.lower()
    ancestor = table.parent
    enclosing: exp.CTE | None = None
    while ancestor is not None:
        if isinstance(ancestor, exp.CTE):
            enclosing = ancestor
        if with_clause := ancestor.args.get("with_") or ancestor.args.get("with"):
            for cte in with_clause.expressions:
                if cte is enclosing:
                    if with_clause.args.get("recursive") and cte.alias_or_name.lower() == name:
                        return cte
                    break
                if cte.alias_or_name.lower() == name:
                    return cte
        ancestor = ancestor.parent
    return None


@dataclass(slots=True)
class SelectScope:
    alias_map: dict[str, TableSchema]
    referenced: list[tuple[str, TableSchema]]
    unique_tables: tuple[TableSchema, ...]
    has_unknown_source: bool
    partition_selected: set[str]
    predicates: list[tuple[exp.Expression, exp.Join | None]]
    sources: tuple[tuple[exp.Expression, exp.Join | None], ...]
    cte_sources: dict[str, exp.CTE]


def _virtual_schema(
    stmt: ParsedStatement, source: exp.CTE | exp.Subquery, catalog: Catalog,
    schemas: dict[int, TableSchema | None],
) -> TableSchema | None:
    key = id(source)
    if key in schemas:
        return schemas[key]
    schemas[key] = None  # A recursive reference cannot supply columns during inference.
    query = source.this
    while isinstance(query, (exp.SetOperation, exp.Subquery)):
        query = query.this
    if not isinstance(query, exp.Select):
        return None
    expanded = _expand_select_projections(query, _select_scope(stmt, query, catalog))
    if not expanded:
        return None
    aliases = source.alias_column_names
    if len(aliases) > len(expanded):
        return None
    columns: dict[str, ColumnInfo] = {}
    for i, (name, family, raw_type, projection) in enumerate(expanded):
        name = aliases[i] if i < len(aliases) else name
        if not name or name == "*" or name.lower() in columns:
            return None
        inner = _unwrap_bool_expr(projection.this if isinstance(projection, exp.Alias) else projection)
        if isinstance(inner, exp.Literal) and inner.is_string and family in {"DATE", "TIMESTAMP"}:
            family = "STRING"
        columns[name.lower()] = ColumnInfo(name, raw_type, family)
    schema = TableSchema(source.alias_or_name, columns=columns, table_model="VIRTUAL")
    schemas[key] = schema
    return schema


def _select_scope(
    stmt: ParsedStatement, select: exp.Select | exp.Delete | exp.Update, catalog: Catalog,
) -> SelectScope:
    key = (catalog.tables.version, stmt.default_catalog, stmt.default_database)
    cache = stmt._select_scope_cache
    if cache is None or cache[0] is not catalog.tables or cache[1] != key:
        cache = stmt._select_scope_cache = (catalog.tables, key, {}, {})
    scopes = cache[2]
    virtual_schemas = cache[3]
    if (cached := scopes.get(id(select))) is not None:
        return cached

    sources = (
        tuple(_iter_select_sources(select))
        if isinstance(select, exp.Select)
        else ((select.this, None),)
    )
    cte_names = stmt.get_ast_index().cte_names
    alias_map: dict[str, TableSchema] = {}
    referenced: list[tuple[str, TableSchema]] = []
    partition_selected: set[str] = set()
    cte_sources: dict[str, exp.CTE] = {}
    has_unknown = False
    for table, _ in sources:
        alias = table.alias_or_name.lower()
        if isinstance(table, exp.Table) and table.name:
            if table.args.get("partition") is not None:
                partition_selected.add(alias)
            cte = (
                visible_cte(table)
                if isinstance(select, exp.Select) and table.name.lower() in cte_names
                else None
            )
            if cte is not None:
                cte_sources[alias] = cte
                if id(cte) not in virtual_schemas:
                    for definition in cte.parent.expressions:
                        _virtual_schema(stmt, definition, catalog, virtual_schemas)
                        if definition is cte:
                            break
                schema = virtual_schemas[id(cte)]
            else:
                schema, _, _ = catalog.resolve_in_context(
                    format_table_ref(table), stmt.default_catalog, stmt.default_database
                )
        elif isinstance(table, exp.Subquery) and alias:
            schema = _virtual_schema(stmt, table, catalog, virtual_schemas)
        else:
            has_unknown = True
            continue
        if schema is None:
            has_unknown = True
            continue
        has_unknown |= not schema.columns
        alias_map[alias] = schema
        if isinstance(table, exp.Table):
            alias_map.setdefault(table.name.lower(), schema)
        referenced.append((alias, schema))

    where = select.args.get("where")
    predicates = [(where, None)] if where is not None else []
    predicates.extend(
        (join.args["on"], join)
        for join in select.args.get("joins") or ()
        if join.args.get("on") is not None
    )
    unique_tables = tuple({id(schema): schema for _, schema in referenced}.values())
    scope = SelectScope(
        alias_map, referenced, unique_tables, has_unknown, partition_selected, predicates, sources,
        cte_sources,
    )
    scopes[id(select)] = scope
    return scope


def _resolve_column_schema(
    col: exp.Column, alias_map: dict[str, TableSchema],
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
    seen_tables: set[int] = set()
    for schema in alias_map.values():
        key = id(schema)
        if key in seen_tables:
            continue
        seen_tables.add(key)
        col_info = schema.get_column(col_name)
        if col_info is not None:
            matches.append((schema, col_info))
    if len(matches) == 1:
        return matches[0]
    return None, None


def _is_partition_column(
    col: exp.Column, scope: SelectScope, fallback_cols: AbstractSet[str]
) -> bool:
    name = col.name.lower()
    if col.table:
        schema = scope.alias_map.get(col.table.lower())
        if schema is not None and schema.columns:
            return name in schema.partition_set
    else:
        owners = [table for table in scope.unique_tables if table.get_column(name) is not None]
        if owners:
            return len(owners) == 1 and name in owners[0].partition_set
    return (not scope.alias_map or scope.has_unknown_source) and name in fallback_cols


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
        rule_id="LH201", severity=Severity.CRITICAL,
        title="Partition pruning disabled by function wrap",
        description="Wrapping a partition column in a function inside WHERE/ON forces a full-partition scan.",
    )

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None:
            return []

        fallback_cols = (
            set(config.audit.partition_columns) if config is not None else _COMMON_PARTITION_COLS
        )
        diagnostics: list[Diagnostic] = []
        seen: set[tuple[int, str, str]] = set()

        for select in stmt.get_ast_index().selects:
            scope = _select_scope(stmt, select, catalog)
            for pred, _ in scope.predicates:
                pred_min_line = None
                rendered: dict[int, tuple[str, int]] = {}
                stack: list[tuple[exp.Expression, exp.Expression | None]] = [(pred, None)]
                while stack:
                    node, wrapper = stack.pop()
                    if node is not pred and isinstance(node, exp.Query):
                        continue
                    if isinstance(node, exp.Column):
                        if wrapper is None or not _is_partition_column(node, scope, fallback_cols):
                            continue
                        if pred_min_line is None:
                            anchor = _WHERE_RE if isinstance(pred, exp.Where) else _ON_RE
                            pred_min_line = find_line_in_statement(stmt, anchor)
                        if id(wrapper) not in rendered:
                            sql = wrapper.sql()
                            rendered[id(wrapper)] = (
                                sql, find_line_in_statement(stmt, sql, pred_min_line),
                            )
                        func_sql, line = rendered[id(wrapper)]
                        col_sql = node.sql()
                        if line == stmt.start_line:
                            line = find_line_in_statement(stmt, col_sql, pred_min_line)
                        key = (line, node.table.lower(), node.name.lower())
                        if key in seen:
                            continue
                        seen.add(key)
                        diagnostics.append(
                            make_diagnostic(
                                self.spec, stmt, line,
                                f"Partition column `{col_sql}` is wrapped in `{func_sql}`, disabling partition pruning.",
                                f"Rewrite using a half-open range predicate directly on `{col_sql}` (e.g. `{col_sql} >= '2026-11-01' AND {col_sql} < '2026-12-01'`).",
                            )
                        )
                        continue
                    if wrapper is None and (
                        isinstance(node, _WRAPPING_ARITHMETIC)
                        or (
                            isinstance(node, exp.Func)
                            and not isinstance(
                                node, (exp.Connector, exp.Predicate, exp.Unary, exp.Paren)
                            )
                        )
                    ):
                        wrapper = node
                    stack.extend((child, wrapper) for child in node.iter_expressions())
        return diagnostics


def _cols_outside_subqueries(expr: exp.Expression | None) -> list[exp.Column]:
    """Return all `exp.Column` nodes in `expr` without descending into subqueries."""
    if expr is None:
        return []
    return [node for node in _walk_in_scope(expr) if isinstance(node, exp.Column) and node.name]


def _unwrap_bool_expr(node: exp.Expression | None) -> exp.Expression | None:
    while isinstance(node, (exp.Where, exp.Paren)):
        node = node.this
    return node


def _col_ref_key(
    col: exp.Column, alias_map: dict[str, TableSchema], referenced: list[tuple[str, TableSchema]],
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
        owners = [alias for alias, schema in referenced if schema.name.lower() == qual]
        return (owners[0], col_low) if len(owners) == 1 else None

    if len(referenced) == 1:
        return (referenced[0][0], col_low)

    owners = [alias for alias, s in referenced if col_low in s.partition_set]
    if len(owners) == 1:
        return (owners[0], col_low)
    return None


def _leaf_direct_bound_cols(
    leaf: exp.Expression, alias_map: dict[str, TableSchema],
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
        if not isinstance(pattern, exp.Literal) or not pattern.is_string:
            return [], None
        if not pattern.this or pattern.this.startswith(("%", "_")) or is_template_value(pattern.this):
            return [], None
        columns = []
        for column in _cols_outside_subqueries(target):
            _, info = _resolve_column_schema(column, alias_map)
            if info is None or info.normalized_type in {"STRING", "UNKNOWN"}:
                columns.append(column)
        return columns, None

    return [], None


_ColumnRef = tuple[str, str]


def _analyze_predicate(
    expr: exp.Expression | None, resolve_ref: Callable[[exp.Column], _ColumnRef | None],
    alias_map: dict[str, TableSchema],
) -> tuple[set[_ColumnRef], list[tuple[_ColumnRef, _ColumnRef]], bool]:
    """Return direct bounds, conjunctive column equalities, and dynamic fragments."""
    node = _unwrap_bool_expr(expr)
    if isinstance(node, (exp.And, exp.Or)):
        left, left_pairs, left_dynamic = _analyze_predicate(node.this, resolve_ref, alias_map)
        right, right_pairs, right_dynamic = _analyze_predicate(node.expression, resolve_ref, alias_map)
        dynamic = left_dynamic or right_dynamic
        if isinstance(node, exp.And):
            if len(left) < len(right):
                left, right = right, left
            left.update(right)
            left_pairs.extend(right_pairs)
            return left, left_pairs, dynamic
        return left & right, [], dynamic
    if node is None or isinstance(node, (exp.Is, exp.Not, exp.Query)):
        return set(), [], False
    if isinstance(node, exp.Literal) and node.this == "__lh_var__":
        return set(), [], True

    direct, pair = _leaf_direct_bound_cols(node, alias_map)
    refs = {ref for column in direct if (ref := resolve_ref(column)) is not None}
    if pair is not None:
        left_ref, right_ref = map(resolve_ref, pair)
        if left_ref is not None and right_ref is not None and left_ref != right_ref:
            return refs, [(left_ref, right_ref)], False
    return refs, [], False


def _join_bound_aliases(scope: SelectScope) -> dict[int, set[str]]:
    """Identify inputs whose scans may be restricted by each JOIN's ON predicate."""
    allowed: dict[int, set[str]] = {}
    left_aliases: set[str] = set()
    for source, join in scope.sources:
        alias = source.alias_or_name.lower()
        if join is not None:
            if join.side == "LEFT":
                allowed[id(join)] = {alias}
            elif join.side == "RIGHT":
                allowed[id(join)] = left_aliases.copy()
            elif join.side == "FULL":
                allowed[id(join)] = set()
            else:
                allowed[id(join)] = left_aliases | {alias}
        left_aliases.add(alias)
    return allowed


def _cte_pushed_partition_cols(
    stmt: ParsedStatement, select: exp.Select, scan_alias: str, schema: TableSchema,
    catalog: Catalog,
) -> bool:
    """Check whether every consumer filters a pass-through CTE partition column."""
    cte = _enclosing_cte(select)
    if cte is None or cte.parent.args.get("recursive"):
        return False
    query = select
    while query is not cte:
        if any(
            query.args.get(key) is not None for key in ("group", "limit", "offset", "qualify")
        ) or (isinstance(query, exp.Select) and query.args.get("distinct") is not None):
            return False
        query = query.parent
    if any(
        isinstance(node, (exp.AggFunc, exp.Window))
        for projection in select.expressions
        for node in _walk_in_scope(projection)
    ):
        return False

    scope = _select_scope(stmt, select, catalog)
    first_query = cte.this
    while isinstance(first_query, (exp.SetOperation, exp.Subquery)):
        first_query = first_query.this
    positional_names = cte.alias_column_names or [
        projection.alias_or_name for projection in first_query.expressions
    ]
    exposed: set[str] = set()
    partitions = {(scan_alias, part) for part in schema.partition_set}
    for index, projection in enumerate(select.expressions):
        inner = projection.this if isinstance(projection, exp.Alias) else projection
        if isinstance(inner, exp.Star) or (isinstance(inner, exp.Column) and inner.is_star):
            if not cte.alias_column_names and (
                len(scope.sources) == 1
                or isinstance(inner, exp.Column)
                and inner.table.lower() == scan_alias
            ):
                exposed.update(schema.partition_set)
        elif (
            isinstance(inner, exp.Column)
            and index < len(positional_names)
            and _col_ref_key(inner, scope.alias_map, scope.referenced) in partitions
        ):
            exposed.add(positional_names[index].lower())
    if not exposed:
        return False

    found = False
    for outer in stmt.get_ast_index().selects:
        if _enclosing_cte(outer) is cte:
            continue
        outer_scope = _select_scope(stmt, outer, catalog)
        aliases = {
            alias for alias, definition in outer_scope.cte_sources.items() if definition is cte
        }
        if not aliases:
            continue
        found = True
        eligible = _join_bound_aliases(outer_scope)
        bounded: set[str] = set()

        def resolve(
            column: exp.Column, aliases: set[str] = aliases,
            single_source: bool = len(outer_scope.sources) == 1,
        ) -> _ColumnRef | None:
            if column.name.lower() not in exposed:
                return None
            alias = column.table.lower()
            if not alias and single_source:
                alias = next(iter(aliases))
            return (alias, column.name.lower()) if alias in aliases else None

        for predicate, join in outer_scope.predicates:
            refs, _, _ = _analyze_predicate(predicate, resolve, outer_scope.alias_map)
            bounded.update(
                alias for alias, _ in refs if join is None or alias in eligible[id(join)]
            )
        if not aliases <= bounded:
            return False
    return found


def _find_scan_line(stmt: ParsedStatement, name: str) -> int:
    lower_name = name.lower()
    for offset, line in enumerate(stmt.get_lower_lines()):
        for match in _FROM_JOIN_RE.finditer(line):
            if match[1].rsplit(".", 1)[-1].strip(' `"') == lower_name:
                return stmt.start_line + offset
    return find_line_in_statement(stmt, name)


def _analyze_missing_partition_filters(
    stmt: ParsedStatement, catalog: Catalog,
) -> tuple[list[Diagnostic], list[dict[str, Any]]]:
    """Analyze partition filters on `stmt`; return `(diagnostics, indeterminate_checks)`."""
    if stmt.expression is None:
        return [], []

    ast_idx = stmt.get_ast_index()
    diagnostics: list[Diagnostic] = []
    indeterminate: list[dict[str, Any]] = []
    seen: set[str] = set()
    seen_indet: set[str] = set()

    scans: list[exp.Select | exp.Delete | exp.Update] = list(ast_idx.selects)
    write = stmt.expression
    if (
        isinstance(write, (exp.Delete, exp.Update))
        and isinstance(write.this, exp.Table)
        and write.args.get("where") is not None
    ):
        scans.append(write)

    for scan in scans:
        scope = _select_scope(stmt, scan, catalog)
        referenced = scope.referenced
        if not any(schema.partition_columns for _, schema in referenced):
            continue
        eligible = _join_bound_aliases(scope)

        def resolve(column: exp.Column, scope: SelectScope = scope) -> _ColumnRef | None:
            return _col_ref_key(column, scope.alias_map, scope.referenced)

        constrained_refs: set[_ColumnRef] = set()
        links: dict[_ColumnRef, set[_ColumnRef]] = {}
        dynamic_aliases: set[str] = set()
        for pred, join in scope.predicates:
            refs, pairs, dynamic = _analyze_predicate(pred, resolve, scope.alias_map)
            allowed = eligible[id(join)] if join is not None else None
            constrained_refs.update(ref for ref in refs if allowed is None or ref[0] in allowed)
            for left, right in pairs:
                if allowed is None or right[0] in allowed:
                    links.setdefault(left, set()).add(right)
                if allowed is None or left[0] in allowed:
                    links.setdefault(right, set()).add(left)
            if dynamic:
                dynamic_aliases.update(
                    allowed if allowed is not None else (a for a, _ in referenced)
                )

        queue = deque(constrained_refs)
        while queue:
            for bound in links.get(queue.popleft(), ()):
                if bound not in constrained_refs:
                    constrained_refs.add(bound)
                    queue.append(bound)

        for alias, schema in referenced:
            if schema.table_model == "VIRTUAL" or not schema.partition_columns:
                continue
            if alias in scope.partition_selected or any(
                (alias, part) in constrained_refs for part in schema.partition_set
            ):
                continue
            if isinstance(scan, exp.Select) and _cte_pushed_partition_cols(
                stmt, scan, alias, schema, catalog
            ):
                continue

            dedup_key = schema.full_name.lower()
            line = _find_scan_line(stmt, schema.name)
            if alias in dynamic_aliases:
                if dedup_key not in seen_indet:
                    seen_indet.add(dedup_key)
                    indeterminate.append(
                        {
                            "rule_id": "LH202", "table": schema.full_name,
                            "file_path": stmt.file_path, "line": line,
                            "reason": "Dynamic template predicate placeholder prevents static partition-filter verification.",
                        }
                    )
                continue

            if dedup_key not in seen:
                seen.add(dedup_key)
                parts_str = ", ".join(schema.partition_columns)
                diagnostics.append(
                    make_diagnostic(
                        MissingPartitionFilterRule.spec, stmt, line,
                        f"Partitioned table `{schema.full_name}` (partitioned by `{parts_str}`) is scanned without a partition predicate.",
                        f"Add a filter on `{parts_str}` in `WHERE` (or `JOIN ... ON` for outer-joined tables).",
                    )
                )
    return diagnostics, indeterminate


def analyze_missing_partition_filters(
    stmt: ParsedStatement, catalog: Catalog,
) -> tuple[list[Diagnostic], list[dict[str, Any]]]:
    """Public single-pass LH202 analysis returning `(diagnostics, indeterminate_checks)`."""
    return _analyze_missing_partition_filters(stmt, catalog)


class MissingPartitionFilterRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH202", severity=Severity.CRITICAL,
        title="Missing partition filter on partitioned table",
        description="Queries and filtered DELETE/UPDATE statements can scan all partitions if they omit a partition predicate.",
    )

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        diagnostics, _ = _analyze_missing_partition_filters(stmt, catalog)
        return diagnostics


class ImplicitTypeCastRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH203", severity=Severity.CRITICAL,
        title="Implicit type cast in JOIN/WHERE comparison",
        description="Incompatible comparisons in WHERE, JOIN ON, HAVING, or SELECT expressions (including CASE WHEN) can force runtime casts.",
    )

    def _check_col_vs_expr(
        self, stmt: ParsedStatement, cmp_node: exp.Expression, left: exp.Expression | None,
        right: exp.Expression | None, alias_map: dict[str, TableSchema], seen: set[tuple[int, str]],
        diagnostics: list[Diagnostic],
    ) -> bool:
        if not isinstance(left, exp.Column) or right is None:
            return False
        l_schema, l_col = _resolve_column_schema(left, alias_map)
        if l_schema is None or l_col is None:
            return False
        if isinstance(right, exp.Column):
            r_schema, r_col = _resolve_column_schema(right, alias_map)
            if r_schema is None or r_col is None:
                return False
            right_family = r_col.normalized_type
            right_type = r_col.data_type or r_col.normalized_type
            right_desc = f"`{r_schema.name}.{r_col.name}` ({right_type})"
            suggestion = f"Align column types in DDL or explicitly `CAST({left.sql()} AS {right_type})` before joining."
        else:
            literal = right.this if isinstance(right, exp.Neg) else right
            if not isinstance(literal, (exp.Literal, exp.Boolean)):
                return False
            if isinstance(literal, exp.Literal) and literal.is_string:
                if is_template_value(literal.this):
                    return False
                right_family = (
                    _infer_expr_type_family(literal, alias_map)
                    if l_col.normalized_type in {"DATE", "TIMESTAMP"}
                    else "STRING"
                )
            else:
                right_family = _infer_expr_type_family(literal, alias_map)
            right_desc = f"`{right.sql()}` ({right_family} literal)"
            suggestion = (
                f"Compare `{l_col.name}` with a {l_col.data_type or l_col.normalized_type} value or use an explicit cast."
            )
        if _are_incompatible_types(l_col.normalized_type, right_family):
            cmp_sql = cmp_node.sql()
            line = find_line_in_statement(stmt, cmp_sql)
            key = (line, cmp_sql)
            if key in seen:
                return True
            seen.add(key)
            diagnostics.append(
                make_diagnostic(
                    self.spec, stmt, line,
                    (
                        f"Implicit cast in `{cmp_sql}`: "
                        f"`{l_schema.name}.{l_col.name}` ({l_col.data_type or l_col.normalized_type}) vs "
                        f"{right_desc}."
                    ),
                    suggestion,
                )
            )
            return True
        return False

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None:
            return []

        diagnostics: list[Diagnostic] = []
        seen: set[tuple[int, str]] = set()
        comparisons = (exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)

        for select in stmt.get_ast_index().selects:
            scope = _select_scope(stmt, select, catalog)
            if not scope.alias_map:
                continue
            predicates = [pred for pred, _ in scope.predicates]
            if (having := select.args.get("having")) is not None:
                predicates.append(having)
            predicates.extend(proj for proj in select.expressions if not isinstance(proj, exp.Query))
            for pred in predicates:
                for comparison in _walk_in_scope(pred):
                    left = _unwrap_bool_expr(comparison.this)
                    if isinstance(comparison, comparisons):
                        right = _unwrap_bool_expr(comparison.expression)
                        if not isinstance(left, exp.Column):
                            left, right = right, left
                        others = (right,)
                    elif isinstance(comparison, exp.Between):
                        others = (comparison.args.get("low"), comparison.args.get("high"))
                    elif isinstance(comparison, exp.In):
                        others = comparison.expressions
                    else:
                        continue
                    if not isinstance(left, exp.Column):
                        continue
                    for other in others:
                        if self._check_col_vs_expr(
                            stmt, comparison, left, _unwrap_bool_expr(other), scope.alias_map, seen,
                            diagnostics,
                        ):
                            break
        return diagnostics


class SelectStarRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH204", severity=Severity.WARNING, title="SELECT * used in query",
        description="SELECT * breaks columnar pruning and makes downstream schemas fragile to upstream column additions.",
    )

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None:
            return []

        diagnostics: list[Diagnostic] = []
        seen_lines: set[int] = set()
        skip_cte_star = config is not None and config.audit.allow_cte_select_star
        for select in stmt.get_ast_index().selects:
            parent = select.parent
            while isinstance(parent, (exp.SetOperation, exp.Subquery)):
                parent = parent.parent
            if isinstance(parent, exp.Exists) or (skip_cte_star and _enclosing_cte(select)):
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
                            self.spec, stmt, line,
                            f"Avoid `{proj.sql()}` in production ETL pipelines.",
                            "Explicitly list only the required columns to enable columnar pruning and protect downstream contracts.",
                        )
                    )
        return diagnostics


class InsertWithoutColumnListRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH205", severity=Severity.WARNING,
        title="INSERT without explicit target column list",
        description="Positional INSERT silently corrupts data or fails whenever target table columns are added or reordered.",
    )

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None:
            return []

        has_insert = isinstance(stmt.expression, exp.Insert)
        header = _INSERT_HEADER_RE.match(stmt.sql)
        if not has_insert and not header:
            return []

        if isinstance(stmt.expression, exp.Insert):
            table, columns = _extract_insert_target(stmt.expression)
            if columns is not None or stmt.expression.args.get("by_name"):
                return []
            target_name = table.name if table is not None else "target_table"
        else:
            # Fallback check if parsed as Command
            rest = stmt.sql[header.end() :].lstrip()
            if rest.startswith("("):
                return []
            target_name = header.group(1)

        line = find_line_in_statement(stmt, _INSERT_RE)
        return [
            make_diagnostic(
                self.spec, stmt, line,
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

    def constrained(node: exp.Expression | None) -> bool:
        node = _unwrap_bool_expr(node)
        if isinstance(node, exp.And):
            return constrained(node.this) or constrained(node.expression)
        if isinstance(node, exp.Or):
            return constrained(node.this) and constrained(node.expression)
        if not isinstance(node, (exp.EQ, exp.NullSafeEQ)):
            return False
        left = _unwrap_bool_expr(node.left)
        right_node = _unwrap_bool_expr(node.right)
        if not isinstance(left, exp.Column) or not isinstance(right_node, exp.Column):
            return False
        left_q, right_q = left.table.lower(), right_node.table.lower()
        return (left_q in right and right_q in others) or (right_q in right and left_q in others)

    return constrained(select.args.get("where"))


class UnconstrainedJoinRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH206", severity=Severity.CRITICAL,
        title="Unconstrained JOIN / Cartesian product risk",
        description="CROSS JOIN or JOIN without an ON/USING predicate multiplies row counts and risks cluster OOM.",
    )

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None:
            return []

        diagnostics: list[Diagnostic] = []
        for select in stmt.get_ast_index().selects:
            for join in select.args.get("joins") or []:
                if join.method == "NATURAL" or isinstance(join.this, (exp.Lateral, exp.Unnest)):
                    continue
                on_expr = _unwrap_bool_expr(join.args.get("on"))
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
                            self.spec, stmt, line, f"Unconstrained join detected (`{join.sql()}`).",
                            "Add a selective `ON` join condition on business keys or verify if a cross product is strictly required.",
                        )
                    )
        return diagnostics


class OrderByWithoutLimitRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH207", severity=Severity.WARNING, title="Global ORDER BY without LIMIT",
        description="Sorting an entire result set without LIMIT forces single-node merge sort in Doris/StarRocks/Spark.",
    )

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None:
            return []

        top_select = stmt.expression
        if isinstance(top_select, (exp.Insert, exp.Create)):
            top_select = top_select.expression
        while isinstance(top_select, exp.Subquery) and not top_select.args.get("order"):
            top_select = top_select.this
        if not isinstance(top_select, exp.Query):
            return []

        if top_select.args.get("order") is not None and top_select.args.get("limit") is None:
            line = find_line_in_statement(stmt, "ORDER BY")
            return [
                make_diagnostic(
                    self.spec, stmt, line,
                    "Top-level `ORDER BY` has no `LIMIT`, causing an expensive global sort.",
                    "Remove `ORDER BY` inside batch ETL `INSERT` statements, or add `LIMIT N` for Top-N queries.",
                )
            ]
        return []


class MultipleCountDistinctRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH208", severity=Severity.WARNING,
        title="Multiple COUNT(DISTINCT ...) in single SELECT",
        description="Multiple COUNT(DISTINCT) expressions expand data shuffling or serialize aggregation in OLAP engines.",
    )

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None:
            return []

        ast_idx = stmt.get_ast_index()
        if not ast_idx.has_distinct_count:
            return []

        diagnostics: list[Diagnostic] = []
        for select in ast_idx.selects:
            distinct_counts = ast_idx.distinct_counts_by_select.get(id(select), 0)
            if distinct_counts >= 2:
                start_line = min(
                    (token.meta["line"] for token in select.expressions if "line" in token.meta),
                    default=1,
                )
                line = find_line_in_statement(stmt, _COUNT_RE, stmt.start_line + start_line - 1)
                diagnostics.append(
                    make_diagnostic(
                        self.spec, stmt, line,
                        f"Found {distinct_counts} `COUNT(DISTINCT ...)` metrics in a single SELECT.",
                        "Consider `BITMAP_UNION_COUNT` / `NDV` (Doris/StarRocks) or split via GROUPING SETS / pre-aggregation.",
                    )
                )
        return diagnostics


class LeadingWildcardLikeRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH209", severity=Severity.INFO, title="Leading wildcard in LIKE pattern",
        description="Patterns starting with `%` cannot utilize prefix/ngram inverted indexes cleanly.",
    )

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None:
            return []

        diagnostics: list[Diagnostic] = []
        for like_node in stmt.get_ast_index().likes:
            rhs = like_node.expression
            if isinstance(rhs, exp.Literal) and rhs.is_string and str(rhs.this).startswith("%"):
                line = find_line_in_statement(stmt, like_node.sql())
                diagnostics.append(
                    make_diagnostic(
                        self.spec, stmt, line,
                        f"Leading wildcard pattern `{like_node.sql()}` prevents prefix index lookup.",
                        "Use Doris `MATCH_ANY` / inverted tokenized index or avoid leading `%` where possible.",
                    )
                )
        return diagnostics


class SqlParseErrorRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH001", severity=Severity.CRITICAL, title="SQL syntax / parse error",
        description="Statements that fail SQL parsing or start with unrecognized keywords should not silently pass CI.",
    )

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if not stmt.sql or is_create_table_statement(stmt):
            return []

        kw_m = _LEADING_KEYWORD_RE.match(stmt.sanitized_sql or stmt.sql)
        lead_kw = kw_m.group(1).upper() if kw_m else ""
        is_utility = (
            lead_kw in _ALLOWED_ADMIN_COMMANDS and lead_kw not in _DDL_DML_KEYWORDS
        ) or bool(
            lead_kw == "ALTER" and not stmt.parse_error
            and _ALTER_UTILITY_RE.match(stmt.sanitized_sql or stmt.sql)
        )
        is_broken = not is_utility and (
            isinstance(stmt.expression, exp.Command) or stmt.expression is None
            or (lead_kw == "ALTER" and stmt.parse_error)
        )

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
                self.spec, stmt, line, f"SQL parse failed ({stmt.dialect}): {err_summary}",
                "Fix the SQL syntax error or typo before running or merging.",
            )
        ]


def _is_alias_allowed_context(col: exp.Column, stop_at: exp.Select) -> bool:
    cur = col.parent
    while cur is not None and cur is not stop_at:
        if isinstance(cur, (exp.Order, exp.Group, exp.Having, exp.Qualify)):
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


def _has_outer_column(
    stmt: ParsedStatement, select: exp.Select, catalog: Catalog, name: str
) -> bool:
    parent = select.parent
    while parent is not None and not isinstance(parent, exp.CTE):
        if isinstance(parent, exp.Subquery) and isinstance(parent.parent, (exp.From, exp.Join)):
            break
        if isinstance(parent, exp.Select):
            outer = _select_scope(stmt, parent, catalog)
            if outer.has_unknown_source or any(
                table.get_column(name) for table in outer.unique_tables
            ):
                return True
        parent = parent.parent
    return False


class UnknownColumnRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH210", severity=Severity.CRITICAL, title="Unknown column reference",
        description="Column references must exist on resolved catalog tables.",
    )

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if stmt.expression is None:
            return []

        ast_idx = stmt.get_ast_index()
        is_flink_tvf = bool(_FLINK_TVF_SQL_RE.search(stmt.sql))
        diagnostics: list[Diagnostic] = []
        seen: set[tuple[int, str]] = set()

        for select in ast_idx.selects:
            scope = _select_scope(stmt, select, catalog)
            if not scope.alias_map:
                continue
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
                    schema = scope.alias_map.get(qualifier)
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
                                self.spec, stmt, line,
                                f"Column `{node.name}` does not exist on table `{schema.name}`.",
                                f"Verify `{schema.name}` columns in DDL (found: {', '.join(list(schema.columns)[:8])}).",
                            )
                        )
                    continue

                if scope.has_unknown_source:
                    continue
                if node.name.lower() in lat_cols:
                    continue
                if is_flink_tvf and node.name.lower() in _FLINK_WINDOW_COLS:
                    continue
                if node.name.lower() in output_aliases and _is_alias_allowed_context(node, select):
                    continue

                unique_tables = scope.unique_tables
                if any(
                    s.get_column(node.name) is not None for s in unique_tables
                ) or _has_outer_column(stmt, select, catalog, node.name):
                    continue

                table_names = ", ".join(sorted({s.name for s in unique_tables}))
                line = find_line_in_statement(stmt, node.name)
                key = (line, node.name.lower())
                if key in seen:
                    continue
                seen.add(key)
                diagnostics.append(
                    make_diagnostic(
                        self.spec, stmt, line,
                        f"Column `{node.name}` does not exist on source table(s): {table_names}.",
                        "Fix the column typo or update the upstream table DDL.",
                    )
                )

        return diagnostics


def _infer_expr_type_family(
    node: exp.Expression, alias_map: dict[str, TableSchema],
) -> str:
    while isinstance(node, (exp.Alias, exp.Neg, exp.Paren)):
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
    while isinstance(node, (exp.Alias, exp.Paren)):
        node = node.this
    if isinstance(node, (exp.Cast, exp.TryCast)) and node.to is not None:
        return node.to.sql()
    if isinstance(node, exp.Column):
        _, column = _resolve_column_schema(node, alias_map)
        if column is not None:
            return column.data_type
    return ""


def _numeric_literal(node: exp.Expression) -> Decimal | None:
    sign = ""
    while isinstance(node, (exp.Alias, exp.Paren, exp.Neg)):
        if isinstance(node, exp.Neg):
            sign = "" if sign else "-"
        node = node.this
    if not isinstance(node, exp.Literal) or not node.is_number:
        return None
    try:
        return Decimal(sign + node.this)
    except InvalidOperation:
        return None


def _risks_type_narrowing(
    source: str, target: str, source_family: str, target_family: str, projection: exp.Expression,
) -> bool:
    if not target:
        return False
    if source_family == target_family == "STRING":
        source_length = _STRING_LENGTH_RE.fullmatch(source.strip())
        target_length = _STRING_LENGTH_RE.fullmatch(target.strip())
        return bool(source_length and target_length and int(source_length[1]) > int(target_length[1]))

    literal = _numeric_literal(projection) if target_family in {"INT", "DECIMAL"} else None
    if literal is not None:
        _, digits, exponent = literal.as_tuple()
        scale = -exponent
        for digit in reversed(digits):
            if scale <= 0 or digit:
                break
            scale -= 1
        if target_family == "INT":
            if scale > 0:
                return True
            base = target.split("(", 1)[0].strip().upper()
            bits = _INTEGER_BITS.get(base.removesuffix(" UNSIGNED"))
            if bits is None:
                return False
            if base.endswith(" UNSIGNED") or base == "UNSIGNED":
                return not (0 <= literal < 2**bits)
            return not (-(2 ** (bits - 1)) <= literal < 2 ** (bits - 1))
        shape = _DECIMAL_SHAPE_RE.fullmatch(target)
        if shape is None:
            return False
        target_scale = int(shape[2] or 0)
        integral = max(literal.adjusted() + 1, 0) if literal else 0
        return scale > target_scale or integral > int(shape[1]) - target_scale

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
        if (
            isinstance(sub, exp.EQ)
            and isinstance(sub.this, (exp.Column, exp.Identifier))
            and sub.this.name
        ):
            names.add(sub.this.name.lower())
    return names


def _collect_set_selects(expr: exp.Expression | None) -> list[exp.Select]:
    """Flatten `SELECT` or nested set-operation trees into ordered branch `exp.Select` nodes."""
    branches: list[exp.Select] = []
    stack: list[exp.Expression | None] = [expr]
    while stack:
        cur = stack.pop()
        while isinstance(cur, exp.Subquery):
            cur = cur.this
        if isinstance(cur, exp.Select):
            branches.append(cur)
        elif isinstance(cur, exp.SetOperation):
            stack.append(cur.expression)
            stack.append(cur.this)
    return branches


def _expand_select_projections(
    select: exp.Select, scope: SelectScope,
) -> list[tuple[str, str, str, exp.Expression]] | None:
    """Expand known stars and infer the shape of the SELECT projection."""
    expanded: list[tuple[str, str, str, exp.Expression]] = []
    for proj in select.expressions:
        if isinstance(proj, exp.Star) or (isinstance(proj, exp.Column) and proj.is_star):
            star = proj if isinstance(proj, exp.Star) else proj.this
            if any(star.args.values()):
                return None
            qualifier = proj.table.lower() if isinstance(proj, exp.Column) else ""
            if qualifier:
                tables = (scope.alias_map.get(qualifier),)
            elif scope.has_unknown_source or not scope.referenced or select.args.get("laterals"):
                return None
            else:
                tables = tuple(schema for _, schema in scope.referenced)
            for schema in tables:
                if schema is None or not schema.columns:
                    return None
                expanded.extend(
                    (col.name, col.normalized_type, col.data_type, proj)
                    for col in schema.columns.values()
                )
        else:
            raw_type = _declared_projection_type(proj, scope.alias_map)
            family = (
                normalize_type_family(raw_type)
                if raw_type
                else _infer_expr_type_family(proj, scope.alias_map)
            )
            expanded.append((proj.output_name, family, raw_type, proj))
    return expanded


class InsertColumnMismatchRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH211", severity=Severity.CRITICAL, title="INSERT column / type mismatch",
        description="Checks INSERT target columns, projection counts and types, and risks from numeric or CHAR/VARCHAR narrowing.",
    )

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        if not isinstance(stmt.expression, exp.Insert):
            return []

        if stmt.expression.args.get("by_name"):
            return []
        tbl_node, explicit_cols = _extract_insert_target(stmt.expression)
        if tbl_node is None:
            return []

        full_ref = format_table_ref(tbl_node)
        target_schema, _, _ = catalog.resolve_in_context(
            full_ref, default_catalog=stmt.default_catalog, default_database=stmt.default_database,
        )
        diagnostics: list[Diagnostic] = []

        if target_schema is not None and target_schema.columns and explicit_cols:
            for col_name in explicit_cols:
                if target_schema.get_column(col_name) is None:
                    line = find_line_in_statement(stmt, col_name)
                    diagnostics.append(
                        make_diagnostic(
                            self.spec, stmt, line,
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
        branches = _collect_set_selects(query_expr)
        operation = (
            type(query_expr).__name__.upper()
            if isinstance(query_expr, exp.SetOperation)
            else "UNION"
        )

        if not branches or (not expected_cols and len(branches) < 2):
            return diagnostics

        count_mismatch_reported = False
        seen_type_mismatch: set[tuple[int, str]] = set()
        first_union_count: tuple[int, int] | None = None

        for b_idx, branch in enumerate(branches, start=1):
            expanded = _expand_select_projections(branch, _select_scope(stmt, branch, catalog))
            if expanded is None:
                continue

            if not expected_cols:
                if first_union_count is None:
                    first_union_count = (b_idx, len(expanded))
                elif len(expanded) != first_union_count[1]:
                    first_branch, first_count = first_union_count
                    diagnostics.append(
                        make_diagnostic(
                            self.spec, stmt, stmt.start_line,
                            f"{operation} column count mismatch for `{tbl_node.name}`: branch #{first_branch} produces "
                            f"{first_count} column(s), branch #{b_idx} produces {len(expanded)}.",
                            f"Align the SELECT projection lists across {operation} branches.",
                        )
                    )
                    break
                continue

            if len(expanded) != len(expected_cols):
                if not count_mismatch_reported:
                    count_mismatch_reported = True
                    branch_note = f" ({operation} branch #{b_idx})" if len(branches) > 1 else ""
                    diagnostics.append(
                        make_diagnostic(
                            self.spec, stmt, stmt.start_line,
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
                source_expr = proj.this if isinstance(proj, exp.Alias) else proj
                source_expr = _unwrap_bool_expr(source_expr)
                if (
                    tgt_col.normalized_type == "STRING"
                    and isinstance(source_expr, exp.Literal)
                    and source_expr.is_string
                    and src_family in {"DATE", "TIMESTAMP"}
                ):
                    src_family = "STRING"
                mismatch = _are_incompatible_types(src_family, tgt_col.normalized_type)
                lossy = _risks_type_narrowing(
                    src_type, tgt_col.data_type, src_family, tgt_col.normalized_type, proj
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
                    issue = (
                        "String truncation risk" if src_family == tgt_col.normalized_type == "STRING"
                        else "Positional type mismatch"
                    )
                    diag = make_diagnostic(
                        self.spec, stmt, line,
                        (
                            f"{issue} at column #{idx} (`{target_schema.name}.{tgt_col.name}` "
                            f"expects {tgt_col.data_type}, got {src_type or src_family} from {src_desc})."
                        ),
                        f"Check column order or explicitly `CAST({src_name or proj_sql} AS {tgt_col.data_type})`.",
                    )
                    diag.severity = Severity.WARNING
                    diagnostics.append(diag)

        return diagnostics


class UnpartitionedInsertOverwriteRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH212", severity=Severity.WARNING,
        title="Full-table INSERT OVERWRITE without PARTITION clause",
        description="Running INSERT OVERWRITE on a partitioned table without specifying PARTITION(...) replaces all historical partitions.",
    )

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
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
            tbl_node, _ = _extract_insert_target(stmt.expression)
            if tbl_node is not None:
                target_name = format_table_ref(tbl_node)
                has_partition_clause |= tbl_node.args.get("partition") is not None
            has_partition_clause |= bool(stmt.expression.args.get("partition"))
        else:
            hdr = _INSERT_OVERWRITE_RE.match(sql)
            if hdr:
                target_name = hdr.group(1)

        if not target_name or has_partition_clause:
            return []

        schema, _, _ = catalog.resolve_in_context(
            target_name, default_catalog=stmt.default_catalog,
            default_database=stmt.default_database,
        )
        if schema is None or not schema.partition_columns:
            return []

        part_col = schema.partition_columns[0]
        return [
            make_diagnostic(
                self.spec, stmt, stmt.start_line,
                f"`INSERT OVERWRITE` into partitioned table `{schema.name}` omits `PARTITION (...)`, risking full-table history wipe.",
                f"Specify target partition (`INSERT OVERWRITE TABLE {schema.name} PARTITION (...)`) or use `INSERT INTO` for incremental loads on `{part_col}`.",
            )
        ]


def _is_trivial_where(where: exp.Expression | None) -> bool:
    predicate = _unwrap_bool_expr(where)
    if isinstance(predicate, exp.Boolean):
        return predicate.this is True
    if isinstance(predicate, exp.EQ):
        left = _unwrap_bool_expr(predicate.this)
        right = _unwrap_bool_expr(predicate.expression)
        return isinstance(left, exp.Literal) and left == right
    return False


class DestructiveWriteRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH213", severity=Severity.CRITICAL, title="Destructive or unfiltered write statement",
        description="Flags TRUNCATE TABLE, non-temporary DROP TABLE/DATABASE/SCHEMA, and DELETE/UPDATE with a missing or trivial WHERE.",
    )

    def check(
        self, stmt: ParsedStatement, catalog: Catalog, config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        expr = stmt.expression
        if isinstance(expr, (exp.Delete, exp.Update)):
            where = expr.args.get("where")
            if where is not None and not _is_trivial_where(where):
                return []
            message = f"{expr.key.upper()} has no effective WHERE filter."
            suggestion = "Add a restrictive WHERE clause before executing this write."
        else:
            if isinstance(expr, exp.TruncateTable):
                destructive = not expr.args.get("is_database")
            elif isinstance(expr, exp.Drop):
                destructive = (expr.kind or "").upper() in _DROP_KINDS and not expr.args.get("temporary")
            else:
                destructive = (expr is None or isinstance(expr, exp.Command)) and bool(
                    _DESTRUCTIVE_HEADER_RE.match(stmt.sanitized_sql or stmt.sql)
                )
            if not destructive:
                return []
            message = "This statement removes a table's data or drops a catalog object."
            suggestion = "Verify the target and confirm that the removal is intentional."
        return [make_diagnostic(self.spec, stmt, stmt.start_line, message, suggestion)]


DML_RULES: list[AuditRule] = [
    SqlParseErrorRule(), PartitionPruningDisabledRule(), MissingPartitionFilterRule(),
    ImplicitTypeCastRule(), SelectStarRule(), InsertWithoutColumnListRule(),
    UnconstrainedJoinRule(), OrderByWithoutLimitRule(), MultipleCountDistinctRule(),
    LeadingWildcardLikeRule(), UnknownColumnRule(), InsertColumnMismatchRule(),
    UnpartitionedInsertOverwriteRule(), DestructiveWriteRule(),
]
