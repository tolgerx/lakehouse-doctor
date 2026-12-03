"""Cross-file table and column-level lineage engine and impact analyzer."""

from __future__ import annotations

from collections import Counter, deque
from typing import Any

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

from .catalog import parse_table_ddl
from .models import (
    Catalog,
    ColumnEdge,
    ImpactNode,
    ImpactResult,
    LineageGraph,
    ParsedStatement,
    TableEdge,
    format_table_ref,
    infer_layer,
)

# Output column entry: (output_col_name, [(source_table, source_col, edge_type, transform_sql), ...], transform_sql)
_SourceRef = tuple[str, str, str, str]
_ProjectedCol = tuple[str, list[_SourceRef], str]
_UNRESOLVED_STAR = "<unresolved_star>"
_INVALID_UNION = "<invalid_union>"


def _canonical_table_name(
    tbl: exp.Table,
    catalog: Catalog,
    default_catalog: str | None = None,
    default_database: str | None = None,
) -> str:
    raw = format_table_ref(tbl)
    schema, _, _ = catalog.resolve_in_context(
        raw,
        default_catalog=default_catalog,
        default_database=default_database,
    )
    return schema.full_name if schema else raw


class AmbiguousTableError(ValueError):
    """Raised when an unqualified table name matches multiple tables in lineage impact analysis."""

    def __init__(self, table_name: str, candidates: list[str]) -> None:
        self.table_name = table_name
        self.candidates = candidates
        super().__init__(
            f"Ambiguous table reference '{table_name}'; qualify one of: {', '.join(candidates)}"
        )


def _is_view_or_temp_target(expr: exp.Expression) -> bool:
    """Return True if `expr` creates a VIEW or a TEMPORARY TABLE."""
    if not isinstance(expr, exp.Create):
        return False
    kind = (expr.kind or "").upper()
    if kind == "VIEW":
        return True
    if kind == "TABLE":
        props = expr.args.get("properties")
        if props is not None:
            for prop in getattr(props, "expressions", []) or []:
                if isinstance(prop, exp.TemporaryProperty):
                    return True
    return False


def _collect_physical_tables(
    scope: Scope,
    catalog: Catalog,
    default_catalog: str | None = None,
    default_database: str | None = None,
) -> set[str]:
    """Collect all physical table names referenced in a Scope tree."""
    tables: set[str] = set()
    for node in scope.traverse():
        for src in node.sources.values():
            if isinstance(src, exp.Table) and src.name:
                tables.add(_canonical_table_name(src, catalog, default_catalog, default_database))
    return tables


def _collect_columns_without_subqueries(expr: exp.Expression) -> list[exp.Column]:
    """Collect `exp.Column` nodes within an expression, stopping at nested subqueries."""
    cols: list[exp.Column] = []
    for node in expr.walk(
        prune=lambda n: n is not expr and isinstance(n, (exp.Subquery, exp.Select, exp.Union))
    ):
        if isinstance(node, exp.Column):
            cols.append(node)
    return cols


def _classify_projection(proj: exp.Expression) -> str:
    """Return `'DIRECT'` for pass-through column projections or `'DERIVED'` otherwise."""
    inner = proj.this if isinstance(proj, exp.Alias) else proj
    return "DIRECT" if isinstance(inner, exp.Column) else "DERIVED"


def _merge_source_ref(refs: list[_SourceRef], candidate: _SourceRef) -> None:
    """Insert `candidate`, preferring `DERIVED` over `DIRECT` while keeping per-source transforms."""
    src_tbl, src_col, etype, tx_sql = candidate
    for i, (ex_tbl, ex_col, ex_type, ex_tx) in enumerate(refs):
        if ex_tbl == src_tbl and ex_col == src_col:
            if ex_type != etype and "DERIVED" in (ex_type, etype):
                best_tx = tx_sql if etype == "DERIVED" else ex_tx
                refs[i] = (src_tbl, src_col, "DERIVED", best_tx)
            return
    refs.append(candidate)


def _lookup_virtual_column(
    virtual_columns: dict[str, list[str]] | None,
    table_name: str,
    col_name: str,
) -> str | None:
    if not virtual_columns:
        return None
    cols = virtual_columns.get(table_name.lower())
    if not cols:
        return None
    target = col_name.lower()
    for c in cols:
        if c == "*":
            continue
        if c.lower() == target:
            return c
    return None


def _extract_lateral_bindings(
    select: exp.Select,
    scope: Scope,
    sub_lookup: dict[str, dict[str, list[_SourceRef]]],
    table_sources: dict[str, str],
    catalog: Catalog,
    virtual_columns: dict[str, list[str]] | None,
) -> dict[str, list[_SourceRef]]:
    """Bind `LATERAL VIEW` table/column aliases to their underlying physical column sources."""
    bare_cols: dict[str, list[_SourceRef]] = {}
    laterals: list[exp.Lateral] = list(select.args.get("laterals") or [])
    for join in select.args.get("joins") or []:
        if isinstance(join.this, exp.Lateral):
            laterals.append(join.this)

    for lat in laterals:
        if not isinstance(lat, exp.Lateral):
            continue
        gen_expr = lat.this
        if gen_expr is None:
            continue
        gen_refs: list[_SourceRef] = []
        for col in _collect_columns_without_subqueries(gen_expr):
            for ref in _resolve_column_in_scope(
                col,
                scope,
                sub_lookup,
                table_sources,
                catalog,
                virtual_columns,
                "DERIVED",
                lateral_bare=bare_cols,
            ):
                _merge_source_ref(gen_refs, ref)
        if not gen_refs:
            continue

        ta = lat.args.get("alias")
        if not isinstance(ta, exp.TableAlias):
            continue
        tbl_alias = ta.this.name.lower() if (ta.this and getattr(ta.this, "name", "")) else ""
        col_nodes = ta.expressions or ta.args.get("columns") or []
        for c in col_nodes:
            cname = getattr(c, "name", "")
            if not cname:
                continue
            clow = cname.lower()
            bare_target = bare_cols.setdefault(clow, [])
            for ref in gen_refs:
                _merge_source_ref(bare_target, ref)
            if tbl_alias:
                tbl_bucket = sub_lookup.setdefault(tbl_alias, {})
                tbl_target = tbl_bucket.setdefault(clow, [])
                for ref in gen_refs:
                    _merge_source_ref(tbl_target, ref)
    return bare_cols


def _resolve_column_in_scope(
    col: exp.Column,
    scope: Scope,
    sub_lookup: dict[str, dict[str, list[_SourceRef]]],
    table_sources: dict[str, str],
    catalog: Catalog,
    virtual_columns: dict[str, list[str]] | None,
    proj_type: str,
    lateral_bare: dict[str, list[_SourceRef]] | None = None,
    transform_sql: str = "",
) -> list[_SourceRef]:
    """Resolve a single `exp.Column` against CTE/subquery, lateral views, and table sources."""
    col_name = col.name
    if not col_name:
        return []
    qual = col.table.lower() if col.table else ""
    resolved: list[_SourceRef] = []

    if qual:
        if qual in sub_lookup:
            for src_tbl, src_col, sub_type, sub_tx in sub_lookup[qual].get(col_name.lower(), []):
                combined = "DERIVED" if (proj_type == "DERIVED" or sub_type == "DERIVED") else "DIRECT"
                _merge_source_ref(resolved, (src_tbl, src_col, combined, transform_sql or sub_tx))
        elif qual in table_sources:
            tbl_name = table_sources[qual]
            _merge_source_ref(resolved, (tbl_name, col_name, proj_type, transform_sql or col.sql()))
        return resolved

    if lateral_bare and col_name.lower() in lateral_bare:
        for src_tbl, src_col, sub_type, sub_tx in lateral_bare[col_name.lower()]:
            combined = "DERIVED" if (proj_type == "DERIVED" or sub_type == "DERIVED") else "DIRECT"
            _merge_source_ref(resolved, (src_tbl, src_col, combined, transform_sql or sub_tx))
        return resolved

    matched = False
    for src_key in scope.sources:
        lk = src_key.lower()
        if lk in sub_lookup and col_name.lower() in sub_lookup[lk]:
            for src_tbl, src_col, sub_type, sub_tx in sub_lookup[lk][col_name.lower()]:
                combined = "DERIVED" if (proj_type == "DERIVED" or sub_type == "DERIVED") else "DIRECT"
                _merge_source_ref(resolved, (src_tbl, src_col, combined, transform_sql or sub_tx))
            matched = True
            break
        if lk in table_sources:
            tbl_name = table_sources[lk]
            schema = catalog.get(tbl_name)
            if schema and schema.get_column(col_name) is not None:
                cname = schema.get_column(col_name).name
                _merge_source_ref(
                    resolved,
                    (tbl_name, cname, proj_type, transform_sql or col.sql()),
                )
                matched = True
                break
            vcol = _lookup_virtual_column(virtual_columns, tbl_name, col_name)
            if vcol is not None:
                _merge_source_ref(
                    resolved,
                    (tbl_name, vcol, proj_type, transform_sql or col.sql()),
                )
                matched = True
                break

    if not matched and len(table_sources) == 1:
        only_tbl = next(iter(table_sources.values()))
        _merge_source_ref(resolved, (only_tbl, col_name, proj_type, transform_sql or col.sql()))

    return resolved


def _resolve_scope_outputs(
    scope: Scope,
    catalog: Catalog,
    virtual_columns: dict[str, list[str]] | None = None,
    default_catalog: str | None = None,
    default_database: str | None = None,
    warnings_out: list[dict[str, Any]] | None = None,
    stmt_file: str = "",
    target_table: str = "",
) -> list[_ProjectedCol]:
    """Recursively resolve ordered output columns and their physical sources for a Scope."""
    if isinstance(scope.expression, exp.Union):
        union_branches = (
            getattr(scope, "set_operation_scopes", None)
            or getattr(scope, "union_scopes", None)
            or []
        )
        if not union_branches:
            return []
        branch_outputs = [
            _resolve_scope_outputs(
                branch,
                catalog,
                virtual_columns,
                default_catalog,
                default_database,
                warnings_out=warnings_out,
                stmt_file=stmt_file,
                target_table=target_table,
            )
            for branch in union_branches
        ]
        if any(any(tx == _INVALID_UNION for _, _, tx in b) for b in branch_outputs):
            return [(_INVALID_UNION, [], _INVALID_UNION)]

        has_unresolved_star = any(
            any(tx == _UNRESOLVED_STAR for _, _, tx in b) for b in branch_outputs
        )
        branch_counts = [len(b) for b in branch_outputs]
        if has_unresolved_star or len(set(branch_counts)) > 1:
            if warnings_out is not None:
                reason = (
                    f"UNION branches for `{target_table or '<query>'}` contain unresolved `SELECT *`; "
                    "skipped column lineage edges to avoid cross-branch misalignment."
                    if has_unresolved_star
                    else f"UNION branches for `{target_table or '<query>'}` produce mismatched column counts "
                    f"({branch_counts}); skipped column lineage edges to avoid cross-branch misalignment."
                )
                warnings_out.append(
                    {
                        "file_path": stmt_file,
                        "target_table": target_table,
                        "reason": reason,
                    }
                )
            return [(_INVALID_UNION, [], _INVALID_UNION)]

        merged: list[_ProjectedCol] = []
        for idx, (name, srcs, tx) in enumerate(branch_outputs[0]):
            combined = list(srcs)
            for extra_cols in branch_outputs[1:]:
                for s in extra_cols[idx][1]:
                    _merge_source_ref(combined, s)
            merged.append((name, combined, tx))
        return merged

    if not isinstance(scope.expression, exp.Select):
        return []

    sub_outputs: dict[str, list[_ProjectedCol]] = {}
    sub_lookup: dict[str, dict[str, list[_SourceRef]]] = {}
    table_sources: dict[str, str] = {}

    for src_alias, src_obj in scope.sources.items():
        key = src_alias.lower()
        if isinstance(src_obj, Scope):
            outs = _resolve_scope_outputs(
                src_obj,
                catalog,
                virtual_columns,
                default_catalog,
                default_database,
                warnings_out=warnings_out,
                stmt_file=stmt_file,
                target_table=target_table,
            )
            sub_outputs[key] = outs
            sub_lookup[key] = {col_name.lower(): srcs for col_name, srcs, _ in outs}
        elif isinstance(src_obj, exp.Table) and src_obj.name:
            table_sources[key] = _canonical_table_name(
                src_obj, catalog, default_catalog, default_database
            )

    lateral_bare = _extract_lateral_bindings(
        scope.expression,
        scope,
        sub_lookup,
        table_sources,
        catalog,
        virtual_columns,
    )

    results: list[_ProjectedCol] = []

    for idx, proj in enumerate(scope.expression.expressions):
        is_bare_star = isinstance(proj, exp.Star)
        is_qual_star = isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star)
        if is_bare_star or is_qual_star:
            qualifier = proj.table.lower() if is_qual_star and proj.table else ""
            target_keys = [qualifier] if qualifier else list(scope.sources.keys())
            if not target_keys:
                results.append(("*", [], _UNRESOLVED_STAR))
            for raw_k in target_keys:
                k = raw_k.lower()
                if k in sub_outputs:
                    outs = sub_outputs[k]
                    if not outs:
                        results.append(("*", [], _UNRESOLVED_STAR))
                    else:
                        for col_name, srcs, tx in outs:
                            if tx in {_UNRESOLVED_STAR, _INVALID_UNION}:
                                results.append(("*", [], _UNRESOLVED_STAR))
                            else:
                                star_tx = f"{raw_k}.{col_name}"
                                results.append((col_name, list(srcs), star_tx))
                elif k in table_sources:
                    tbl_name = table_sources[k]
                    schema = catalog.get(tbl_name)
                    if schema and schema.columns:
                        for col_name in schema.columns:
                            star_tx = f"{tbl_name}.{col_name}"
                            results.append(
                                (
                                    col_name,
                                    [(tbl_name, col_name, "DIRECT", star_tx)],
                                    star_tx,
                                )
                            )
                    elif virtual_columns and tbl_name.lower() in virtual_columns:
                        vcols = virtual_columns[tbl_name.lower()]
                        if not vcols:
                            results.append(("*", [], _UNRESOLVED_STAR))
                        else:
                            for col_name in vcols:
                                if col_name == "*":
                                    results.append(("*", [], _UNRESOLVED_STAR))
                                else:
                                    star_tx = f"{tbl_name}.{col_name}"
                                    results.append(
                                        (
                                            col_name,
                                            [(tbl_name, col_name, "DIRECT", star_tx)],
                                            star_tx,
                                        )
                                    )
                    else:
                        results.append(("*", [], _UNRESOLVED_STAR))
                else:
                    results.append(("*", [], _UNRESOLVED_STAR))
            continue

        out_name = proj.alias or (proj.name if isinstance(proj, exp.Column) else "")
        if not out_name:
            out_name = proj.alias_or_name or f"_col_{idx}"

        tx_sql = proj.sql()
        proj_type = _classify_projection(proj)
        ref_cols = _collect_columns_without_subqueries(proj)
        resolved_srcs: list[_SourceRef] = []

        for col in ref_cols:
            for ref in _resolve_column_in_scope(
                col,
                scope,
                sub_lookup,
                table_sources,
                catalog,
                virtual_columns,
                proj_type,
                lateral_bare=lateral_bare,
                transform_sql=tx_sql,
            ):
                _merge_source_ref(resolved_srcs, ref)

        results.append((out_name, resolved_srcs, tx_sql))

    return results


def _collect_filter_columns(
    root_scope: Scope,
    catalog: Catalog,
    virtual_columns: dict[str, list[str]] | None = None,
    default_catalog: str | None = None,
    default_database: str | None = None,
) -> set[tuple[str, str]]:
    """Collect physical `(table, column)` pairs referenced in WHERE, JOIN ON, or HAVING."""
    filter_refs: set[tuple[str, str]] = set()
    for node in root_scope.traverse():
        if not isinstance(node.expression, exp.Select):
            continue

        sub_lookup: dict[str, dict[str, list[_SourceRef]]] = {}
        table_sources: dict[str, str] = {}
        for src_alias, src_obj in node.sources.items():
            key = src_alias.lower()
            if isinstance(src_obj, Scope):
                outs = _resolve_scope_outputs(
                    src_obj, catalog, virtual_columns, default_catalog, default_database
                )
                sub_lookup[key] = {col_name.lower(): srcs for col_name, srcs, _ in outs}
            elif isinstance(src_obj, exp.Table) and src_obj.name:
                table_sources[key] = _canonical_table_name(
                    src_obj, catalog, default_catalog, default_database
                )

        lateral_bare = _extract_lateral_bindings(
            node.expression,
            node,
            sub_lookup,
            table_sources,
            catalog,
            virtual_columns,
        )

        pred_exprs: list[exp.Expression] = []
        for clause_key in ("where", "having"):
            clause = node.expression.args.get(clause_key)
            if clause is not None:
                pred_exprs.append(clause)
        for join in node.expression.args.get("joins") or []:
            if join.args.get("on") is not None:
                pred_exprs.append(join.args["on"])
            for ucol in join.args.get("using") or []:
                if isinstance(ucol, (exp.Column, exp.Identifier)) and ucol.name:
                    synthetic = exp.column(ucol.name)
                    for src_tbl, src_col, _, _ in _resolve_column_in_scope(
                        synthetic,
                        node,
                        sub_lookup,
                        table_sources,
                        catalog,
                        virtual_columns,
                        "DIRECT",
                        lateral_bare=lateral_bare,
                    ):
                        filter_refs.add((src_tbl, src_col))

        for pred in pred_exprs:
            for col in _collect_columns_without_subqueries(pred):
                for src_tbl, src_col, _, _ in _resolve_column_in_scope(
                    col,
                    node,
                    sub_lookup,
                    table_sources,
                    catalog,
                    virtual_columns,
                    "DIRECT",
                    lateral_bare=lateral_bare,
                ):
                    filter_refs.add((src_tbl, src_col))

    return filter_refs


def _extract_target_and_query(
    expr: exp.Expression,
    catalog: Catalog,
    default_catalog: str | None = None,
    default_database: str | None = None,
) -> tuple[str, list[str] | None, exp.Expression] | None:
    """Extract `(target_table, explicit_columns, query_expr)` from INSERT/CTAS/CREATE VIEW."""
    if isinstance(expr, exp.Insert):
        target_cols: list[str] | None = None
        if isinstance(expr.this, exp.Schema):
            tbl_node = expr.this.this
            target_cols = [c.name for c in expr.this.expressions if hasattr(c, "name") and c.name]
        elif isinstance(expr.this, exp.Table):
            tbl_node = expr.this
        else:
            return None

        if not isinstance(tbl_node, exp.Table) or not tbl_node.name:
            return None
        target_name = _canonical_table_name(tbl_node, catalog, default_catalog, default_database)
        if not target_cols:
            schema = catalog.get(target_name)
            if schema:
                target_cols = list(schema.columns.keys())
        return target_name, target_cols, expr.expression

    if isinstance(expr, exp.Create):
        kind = (expr.kind or "").upper()
        if kind not in {"VIEW", "TABLE"}:
            return None
        if not isinstance(expr.expression, (exp.Select, exp.Union, exp.Subquery)):
            return None
        tbl_node = expr.this.this if isinstance(expr.this, exp.Schema) else expr.this
        if not isinstance(tbl_node, exp.Table) or not tbl_node.name:
            return None
        target_name = _canonical_table_name(tbl_node, catalog, default_catalog, default_database)
        target_cols = None
        if isinstance(expr.this, exp.Schema):
            target_cols = [c.name for c in expr.this.expressions if hasattr(c, "name") and c.name]
        return target_name, target_cols, expr.expression

    return None


def _is_single_source_overwrite(stmt: ParsedStatement, query: exp.Expression) -> bool:
    """Recognize full overwrites whose SELECT cannot change source cardinality."""
    expr = stmt.expression
    if not isinstance(expr, exp.Insert) or not expr.args.get("overwrite"):
        return False
    if any(value for key, value in expr.args.items() if key not in {"this", "expression", "overwrite"}):
        return False
    target = expr.this.this if isinstance(expr.this, exp.Schema) else expr.this
    if not isinstance(target, exp.Table) or target.args.get("partition"):
        return False
    if not isinstance(query, exp.Select) or any(
        value for key, value in query.args.items() if key not in {"expressions", "from_", "from"}
    ):
        return False
    from_clause = query.args.get("from_") or query.args.get("from")
    source = from_clause.this if isinstance(from_clause, exp.From) else None
    return (
        isinstance(source, exp.Table)
        and isinstance(source.this, exp.Identifier)
        and not any(value for key, value in source.args.items() if key not in {"this", "db", "catalog", "alias"})
        and all(isinstance(proj.unalias(), (exp.Column, exp.Star)) for proj in query.expressions)
        and not any(any(star.args.values()) for star in query.find_all(exp.Star))
    )


def build_lineage(statements: list[ParsedStatement], catalog: Catalog) -> LineageGraph:
    """Build project-wide table and column-level lineage from parsed SQL statements."""
    table_set: set[str] = {s.full_name for s in catalog.all_tables()}
    view_set: set[str] = set()
    table_edges_set: set[TableEdge] = set()
    column_edges_set: set[ColumnEdge] = set()
    row_preserving_overwrites: dict[str, str] = {}
    writer_counts: Counter[str] = Counter()

    extracted_stmts: list[tuple[ParsedStatement, str, list[str] | None, exp.Expression]] = []
    for stmt in statements:
        if stmt.expression is None or parse_table_ddl(stmt) is not None:
            continue
        if isinstance(stmt.expression, (exp.Delete, exp.Update, exp.Merge, exp.TruncateTable)):
            node = stmt.expression.this
            targets = stmt.expression.expressions if isinstance(stmt.expression, exp.TruncateTable) else [node]
            for target in targets:
                if isinstance(target, exp.Table):
                    name = _canonical_table_name(target, catalog, stmt.default_catalog, stmt.default_database)
                    writer_counts[name.lower()] += 1
        extracted = _extract_target_and_query(
            stmt.expression,
            catalog,
            default_catalog=stmt.default_catalog,
            default_database=stmt.default_database,
        )
        if extracted is None:
            continue
        target_table, target_cols, query_expr = extracted
        writer_counts[target_table.lower()] += 1
        if query_expr is None:
            continue
        if _is_view_or_temp_target(stmt.expression):
            view_set.add(target_table)
        extracted_stmts.append((stmt, target_table, target_cols, query_expr))

    # Pass 1: resolve virtual schemas to fixpoint for CREATE VIEW / CTAS / temp tables
    virtual_columns: dict[str, list[str]] = {}
    warnings_raw: list[dict[str, Any]] = []
    max_passes = max(len(extracted_stmts) + 1, 16)
    for _ in range(max_passes):
        changed = False
        for stmt, target_table, target_cols, query_expr in extracted_stmts:
            if catalog.get(target_table) is not None:
                continue
            root_scope = build_scope(query_expr)
            if root_scope is None:
                continue
            projected = _resolve_scope_outputs(
                root_scope,
                catalog,
                virtual_columns,
                stmt.default_catalog,
                stmt.default_database,
            )
            if not projected or any(tx == _INVALID_UNION for _, _, tx in projected):
                continue
            cols: list[str] = []
            stop_pos = False
            for idx, (out_name, _, tx_sql) in enumerate(projected):
                if tx_sql == _UNRESOLVED_STAR:
                    cols.append("*")
                    if target_cols:
                        stop_pos = True
                    continue
                if target_cols:
                    if stop_pos or idx >= len(target_cols):
                        break
                    cols.append(target_cols[idx])
                else:
                    cols.append(out_name)
            if cols and virtual_columns.get(target_table.lower()) != cols:
                virtual_columns[target_table.lower()] = cols
                changed = True
        if not changed:
            break

    # Pass 2: build full table edges, projection column edges, and filter column edges
    for stmt, target_table, target_cols, query_expr in extracted_stmts:
        root_scope = build_scope(query_expr)
        if root_scope is None:
            continue

        table_set.add(target_table)
        src_tables = _collect_physical_tables(
            root_scope,
            catalog,
            stmt.default_catalog,
            stmt.default_database,
        )
        for src_tbl in sorted(src_tables):
            if src_tbl != target_table:
                table_set.add(src_tbl)
                table_edges_set.add(
                    TableEdge(source=src_tbl, target=target_table, file_path=stmt.file_path)
                )

        projected = _resolve_scope_outputs(
            root_scope,
            catalog,
            virtual_columns,
            stmt.default_catalog,
            stmt.default_database,
            warnings_out=warnings_raw,
            stmt_file=stmt.file_path,
            target_table=target_table,
        )
        projected_source_keys: set[tuple[str, str]] = set()

        has_invalid_union = any(tx == _INVALID_UNION for _, _, tx in projected)
        has_unresolved_star = any(tx == _UNRESOLVED_STAR for _, _, tx in projected)
        has_insert_mismatch = (
            target_cols is not None
            and not has_invalid_union
            and not has_unresolved_star
            and len(projected) != len(target_cols)
        )
        if (
            writer_counts[target_table.lower()] == 1
            and len(src_tables) == 1
            and not has_unresolved_star
            and not has_insert_mismatch
            and _is_single_source_overwrite(stmt, query_expr)
        ):
            source_table = next(iter(src_tables))
            if source_table.lower() != target_table.lower():
                row_preserving_overwrites[target_table.lower()] = source_table
        if has_insert_mismatch:
            warnings_raw.append(
                {
                    "file_path": stmt.file_path,
                    "target_table": target_table,
                    "reason": (
                        f"INSERT column count mismatch for `{target_table}` "
                        f"(target expects {len(target_cols)}, query produces {len(projected)}); "
                        "skipped positional column lineage edges."
                    ),
                }
            )

        if not has_invalid_union and not has_insert_mismatch:
            for idx, (out_name, srcs, tx_sql) in enumerate(projected):
                if tx_sql == _UNRESOLVED_STAR:
                    if target_cols:
                        # Unknown `*` makes all subsequent positional offsets unreliable
                        break
                    continue
                dest_col = target_cols[idx] if (target_cols and idx < len(target_cols)) else out_name
                for src_tbl, src_col, edge_type, src_tx in srcs:
                    if src_tbl == target_table:
                        continue
                    projected_source_keys.add((src_tbl.lower(), src_col.lower()))
                    column_edges_set.add(
                        ColumnEdge(
                            source_table=src_tbl,
                            source_column=src_col,
                            target_table=target_table,
                            target_column=dest_col,
                            transform=src_tx or tx_sql,
                            file_path=stmt.file_path,
                            edge_type=edge_type,
                        )
                    )

        for src_tbl, src_col in sorted(
            _collect_filter_columns(
                root_scope,
                catalog,
                virtual_columns,
                stmt.default_catalog,
                stmt.default_database,
            )
        ):
            if src_tbl == target_table:
                continue
            if (src_tbl.lower(), src_col.lower()) in projected_source_keys:
                continue
            column_edges_set.add(
                ColumnEdge(
                    source_table=src_tbl,
                    source_column=src_col,
                    target_table=target_table,
                    target_column="<filter>",
                    transform="FILTER/JOIN",
                    file_path=stmt.file_path,
                    edge_type="FILTER",
                )
            )

    layer_rank = {"ODS": 0, "DWD": 1, "DIM": 2, "DWS": 3, "ADS": 4, "OTHER": 5}
    ordered_tables = sorted(table_set, key=lambda t: (layer_rank[infer_layer(t)], t.lower()))
    ordered_table_edges = sorted(table_edges_set, key=lambda e: (e.source, e.target, e.file_path))
    ordered_col_edges = sorted(
        column_edges_set,
        key=lambda e: (e.source_table, e.source_column, e.target_table, e.target_column),
    )

    for conflict in getattr(catalog, "schema_conflicts", ()):
        warn: dict[str, Any] = {
            "file_path": str(conflict.get("file_path", "")),
            "target_table": str(conflict.get("table", "")),
            "reason": str(conflict.get("reason", "")),
        }
        if conflict.get("branch_only_columns"):
            warn["branch_only_columns"] = list(conflict["branch_only_columns"])
        if conflict.get("primary_only_columns"):
            warn["primary_only_columns"] = list(conflict["primary_only_columns"])
        if conflict.get("type_diffs"):
            warn["type_diffs"] = dict(conflict["type_diffs"])
        warnings_raw.append(warn)

    dedup_warnings: list[dict[str, Any]] = []
    seen_warn: set[tuple[str, str, str]] = set()
    for w in warnings_raw:
        wk = (str(w.get("file_path", "")), str(w.get("target_table", "")), str(w.get("reason", "")))
        if wk not in seen_warn:
            seen_warn.add(wk)
            dedup_warnings.append(w)

    return LineageGraph(
        tables=ordered_tables,
        table_edges=ordered_table_edges,
        column_edges=ordered_col_edges,
        catalog=catalog,
        views=sorted(view_set),
        warnings=dedup_warnings,
        row_preserving_overwrites=row_preserving_overwrites,
    )


def analyze_impact(
    graph: LineageGraph,
    target_table: str,
    target_column: str | None = None,
    direction: str = "downstream",
) -> ImpactResult:
    """Perform BFS impact analysis at table level or column level."""
    resolved_table = target_table
    exact = [tbl for tbl in graph.tables if tbl.lower() == target_table.lower()]
    if exact:
        resolved_table = exact[0]
    elif "." not in target_table:
        bare_matches = [
            tbl for tbl in graph.tables if tbl.split(".")[-1].lower() == target_table.lower()
        ]
        if len(bare_matches) == 1:
            resolved_table = bare_matches[0]
        elif len(bare_matches) > 1:
            raise AmbiguousTableError(target_table, sorted(bare_matches))

    if target_column:
        return _analyze_column_impact(graph, resolved_table, target_column, direction)
    return _analyze_table_impact(graph, resolved_table, direction)


def _analyze_table_impact(graph: LineageGraph, root_table: str, direction: str) -> ImpactResult:
    view_set = set(graph.views)
    adj: dict[str, list[str]] = {}
    for edge in graph.table_edges:
        if direction == "upstream":
            adj.setdefault(edge.target, []).append(edge.source)
        else:
            adj.setdefault(edge.source, []).append(edge.target)

    visited: set[str] = {root_table}
    queue: deque[tuple[str, int, list[str]]] = deque([(root_table, 0, [root_table])])
    affected: list[ImpactNode] = []

    while queue:
        cur, hop, path = queue.popleft()
        for nxt in sorted(adj.get(cur, [])):
            if nxt in visited:
                continue
            visited.add(nxt)
            new_path = [*path, nxt]
            affected.append(
                ImpactNode(
                    table=nxt,
                    layer=infer_layer(nxt),
                    hop=hop + 1,
                    path=new_path,
                    is_view=nxt in view_set,
                )
            )
            queue.append((nxt, hop + 1, new_path))

    return ImpactResult(root=root_table, direction=direction, affected=affected)


def _analyze_column_impact(
    graph: LineageGraph,
    root_table: str,
    root_column: str,
    direction: str,
) -> ImpactResult:
    view_set = set(graph.views)
    adj: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    for edge in graph.column_edges:
        src_key = (edge.source_table.lower(), edge.source_column.lower())
        dst_key = (edge.target_table.lower(), edge.target_column.lower())
        if direction == "upstream":
            adj.setdefault(dst_key, []).append(
                (edge.source_table, edge.source_column, edge.edge_type)
            )
        else:
            adj.setdefault(src_key, []).append(
                (edge.target_table, edge.target_column, edge.edge_type)
            )

    start_key = (root_table.lower(), root_column.lower())
    visited: set[tuple[str, str]] = {start_key}
    start_label = f"{root_table}.{root_column}"
    queue: deque[tuple[str, str, int, list[str]]] = deque([(root_table, root_column, 0, [start_label])])
    affected: list[ImpactNode] = []

    while queue:
        cur_tbl, cur_col, hop, path = queue.popleft()
        cur_key = (cur_tbl.lower(), cur_col.lower())
        for nxt_tbl, nxt_col, edge_type in sorted(adj.get(cur_key, [])):
            nxt_key = (nxt_tbl.lower(), nxt_col.lower())
            if nxt_key in visited:
                continue
            visited.add(nxt_key)
            nxt_label = f"{nxt_tbl}.{nxt_col}"
            new_path = [*path, nxt_label]
            affected.append(
                ImpactNode(
                    table=nxt_tbl,
                    layer=infer_layer(nxt_tbl),
                    hop=hop + 1,
                    column=nxt_col,
                    path=new_path,
                    edge_type=edge_type,
                    is_view=nxt_tbl in view_set,
                )
            )
            if nxt_col != "<filter>":
                queue.append((nxt_tbl, nxt_col, hop + 1, new_path))

    return ImpactResult(
        root=root_table,
        column=root_column,
        direction=direction,
        affected=affected,
    )


def to_mermaid(graph: LineageGraph) -> str:
    """Render table lineage graph as a Mermaid flowchart grouped by warehouse layer."""
    layers_order = ["ODS", "DWD", "DIM", "DWS", "ADS", "OTHER"]
    by_layer: dict[str, list[str]] = {layer: [] for layer in layers_order}
    for tbl in graph.tables:
        by_layer[infer_layer(tbl)].append(tbl)

    view_set = set(graph.views)

    def _node_id(name: str) -> str:
        return name.replace(".", "_")

    lines = ["flowchart LR"]
    for layer in layers_order:
        tbls = by_layer[layer]
        if not tbls:
            continue
        lines.append(f"    subgraph {layer}")
        for tbl in tbls:
            if tbl in view_set:
                lines.append(f'        {_node_id(tbl)}(["{tbl} (VIEW)"])')
            else:
                lines.append(f'        {_node_id(tbl)}["{tbl}"]')
        lines.append("    end")

    for edge in graph.table_edges:
        lines.append(f"    {_node_id(edge.source)} --> {_node_id(edge.target)}")

    return "\n".join(lines)
