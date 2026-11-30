"""Cross-file table and column-level lineage engine and impact analyzer."""

from __future__ import annotations

from collections import deque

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
    infer_layer,
)

# Output column entry: (output_col_name, [(source_table, source_col), ...], transform_sql)
_ProjectedCol = tuple[str, list[tuple[str, str]], str]


def _canonical_table_name(tbl: exp.Table, catalog: Catalog) -> str:
    raw = f"{tbl.db}.{tbl.name}" if tbl.db else tbl.name
    schema = catalog.get(raw) or catalog.get(tbl.name)
    return schema.full_name if schema else raw


def _collect_physical_tables(scope: Scope, catalog: Catalog) -> set[str]:
    """Collect all physical table names referenced in a Scope tree."""
    tables: set[str] = set()
    for node in scope.traverse():
        for src in node.sources.values():
            if isinstance(src, exp.Table) and src.name:
                tables.add(_canonical_table_name(src, catalog))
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


def _resolve_scope_outputs(scope: Scope, catalog: Catalog) -> list[_ProjectedCol]:
    """Recursively resolve ordered output columns and their physical sources for a Scope."""
    if isinstance(scope.expression, exp.Union):
        union_branches = (
            getattr(scope, "set_operation_scopes", None)
            or getattr(scope, "union_scopes", None)
            or []
        )
        left_cols = _resolve_scope_outputs(union_branches[0], catalog) if union_branches else []
        right_cols = (
            _resolve_scope_outputs(union_branches[1], catalog)
            if len(union_branches) > 1
            else []
        )
        merged: list[_ProjectedCol] = []
        for idx, (name, srcs, tx) in enumerate(left_cols):
            combined = list(srcs)
            if idx < len(right_cols):
                for s in right_cols[idx][1]:
                    if s not in combined:
                        combined.append(s)
            merged.append((name, combined, tx))
        return merged

    if not isinstance(scope.expression, exp.Select):
        return []

    # Pre-resolve local sources (CTEs/subqueries vs physical tables)
    sub_outputs: dict[str, list[_ProjectedCol]] = {}
    sub_lookup: dict[str, dict[str, list[tuple[str, str]]]] = {}
    table_sources: dict[str, str] = {}

    for src_alias, src_obj in scope.sources.items():
        key = src_alias.lower()
        if isinstance(src_obj, Scope):
            outs = _resolve_scope_outputs(src_obj, catalog)
            sub_outputs[key] = outs
            sub_lookup[key] = {col_name.lower(): srcs for col_name, srcs, _ in outs}
        elif isinstance(src_obj, exp.Table) and src_obj.name:
            table_sources[key] = _canonical_table_name(src_obj, catalog)

    results: list[_ProjectedCol] = []

    for idx, proj in enumerate(scope.expression.expressions):
        # Expand `SELECT *` or `SELECT alias.*`
        is_bare_star = isinstance(proj, exp.Star)
        is_qual_star = isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star)
        if is_bare_star or is_qual_star:
            qualifier = proj.table.lower() if is_qual_star and proj.table else ""
            target_keys = [qualifier] if qualifier else list(scope.sources.keys())
            for raw_k in target_keys:
                k = raw_k.lower()
                if k in sub_outputs:
                    for col_name, srcs, _ in sub_outputs[k]:
                        results.append((col_name, list(srcs), f"{raw_k}.{col_name}"))
                elif k in table_sources:
                    tbl_name = table_sources[k]
                    schema = catalog.get(tbl_name)
                    if schema:
                        for col_name in schema.columns:
                            results.append((col_name, [(tbl_name, col_name)], f"{tbl_name}.{col_name}"))
            continue

        out_name = proj.alias or (proj.name if isinstance(proj, exp.Column) else "")
        if not out_name:
            out_name = proj.alias_or_name or f"_col_{idx}"

        tx_sql = proj.sql()
        ref_cols = _collect_columns_without_subqueries(proj)
        resolved_srcs: list[tuple[str, str]] = []

        for col in ref_cols:
            col_name = col.name
            if not col_name:
                continue
            qual = col.table.lower() if col.table else ""

            if qual:
                if qual in sub_lookup:
                    for pair in sub_lookup[qual].get(col_name.lower(), []):
                        if pair not in resolved_srcs:
                            resolved_srcs.append(pair)
                elif qual in table_sources:
                    pair = (table_sources[qual], col_name)
                    if pair not in resolved_srcs:
                        resolved_srcs.append(pair)
                continue

            # Unqualified column: search child scopes and physical tables
            matched = False
            for src_key in scope.sources:
                lk = src_key.lower()
                if lk in sub_lookup and col_name.lower() in sub_lookup[lk]:
                    for pair in sub_lookup[lk][col_name.lower()]:
                        if pair not in resolved_srcs:
                            resolved_srcs.append(pair)
                    matched = True
                    break
                if lk in table_sources:
                    tbl_name = table_sources[lk]
                    schema = catalog.get(tbl_name)
                    if schema and schema.get_column(col_name) is not None:
                        pair = (tbl_name, schema.get_column(col_name).name)
                        if pair not in resolved_srcs:
                            resolved_srcs.append(pair)
                        matched = True
                        break

            if not matched and len(table_sources) == 1:
                only_tbl = next(iter(table_sources.values()))
                pair = (only_tbl, col_name)
                if pair not in resolved_srcs:
                    resolved_srcs.append(pair)

        results.append((out_name, resolved_srcs, tx_sql))

    return results


def _extract_target_and_query(
    expr: exp.Expression,
    catalog: Catalog,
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
        target_name = _canonical_table_name(tbl_node, catalog)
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
        target_name = _canonical_table_name(tbl_node, catalog)
        target_cols: list[str] | None = None
        if isinstance(expr.this, exp.Schema):
            target_cols = [c.name for c in expr.this.expressions if hasattr(c, "name") and c.name]
        return target_name, target_cols, expr.expression

    return None


def build_lineage(statements: list[ParsedStatement], catalog: Catalog) -> LineageGraph:
    """Build project-wide table and column-level lineage from parsed SQL statements."""
    table_set: set[str] = {s.full_name for s in catalog.all_tables()}
    table_edges_set: set[TableEdge] = set()
    column_edges_set: set[ColumnEdge] = set()

    for stmt in statements:
        if stmt.expression is None or parse_table_ddl(stmt) is not None:
            continue

        extracted = _extract_target_and_query(stmt.expression, catalog)
        if extracted is None:
            continue

        target_table, target_cols, query_expr = extracted
        if query_expr is None:
            continue

        root_scope = build_scope(query_expr)
        if root_scope is None:
            continue

        table_set.add(target_table)
        src_tables = _collect_physical_tables(root_scope, catalog)
        for src_tbl in sorted(src_tables):
            if src_tbl != target_table:
                table_set.add(src_tbl)
                table_edges_set.add(
                    TableEdge(source=src_tbl, target=target_table, file_path=stmt.file_path)
                )

        projected = _resolve_scope_outputs(root_scope, catalog)
        for idx, (out_name, srcs, tx_sql) in enumerate(projected):
            dest_col = target_cols[idx] if (target_cols and idx < len(target_cols)) else out_name
            for src_tbl, src_col in srcs:
                if src_tbl == target_table:
                    continue
                column_edges_set.add(
                    ColumnEdge(
                        source_table=src_tbl,
                        source_column=src_col,
                        target_table=target_table,
                        target_column=dest_col,
                        transform=tx_sql,
                        file_path=stmt.file_path,
                    )
                )

    layer_rank = {"ODS": 0, "DWD": 1, "DIM": 2, "DWS": 3, "ADS": 4, "OTHER": 5}
    ordered_tables = sorted(table_set, key=lambda t: (layer_rank[infer_layer(t)], t.lower()))
    ordered_table_edges = sorted(table_edges_set, key=lambda e: (e.source, e.target, e.file_path))
    ordered_col_edges = sorted(
        column_edges_set,
        key=lambda e: (e.source_table, e.source_column, e.target_table, e.target_column),
    )

    return LineageGraph(
        tables=ordered_tables,
        table_edges=ordered_table_edges,
        column_edges=ordered_col_edges,
        catalog=catalog,
    )


def analyze_impact(
    graph: LineageGraph,
    target_table: str,
    target_column: str | None = None,
    direction: str = "downstream",
) -> ImpactResult:
    """Perform BFS impact analysis at table level or column level."""
    # Normalize table name against graph tables (case-insensitive)
    resolved_table = target_table
    for tbl in graph.tables:
        if tbl.lower() == target_table.lower() or tbl.split(".")[-1].lower() == target_table.lower():
            resolved_table = tbl
            break

    if target_column:
        return _analyze_column_impact(graph, resolved_table, target_column, direction)
    return _analyze_table_impact(graph, resolved_table, direction)


def _analyze_table_impact(graph: LineageGraph, root_table: str, direction: str) -> ImpactResult:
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
    adj: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for edge in graph.column_edges:
        src_key = (edge.source_table.lower(), edge.source_column.lower())
        dst_key = (edge.target_table.lower(), edge.target_column.lower())
        if direction == "upstream":
            adj.setdefault(dst_key, []).append((edge.source_table, edge.source_column))
        else:
            adj.setdefault(src_key, []).append((edge.target_table, edge.target_column))

    start_key = (root_table.lower(), root_column.lower())
    visited: set[tuple[str, str]] = {start_key}
    start_label = f"{root_table}.{root_column}"
    queue: deque[tuple[str, str, int, list[str]]] = deque([(root_table, root_column, 0, [start_label])])
    affected: list[ImpactNode] = []

    while queue:
        cur_tbl, cur_col, hop, path = queue.popleft()
        cur_key = (cur_tbl.lower(), cur_col.lower())
        for nxt_tbl, nxt_col in sorted(adj.get(cur_key, [])):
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
                )
            )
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

    def _node_id(name: str) -> str:
        return name.replace(".", "_")

    lines = ["flowchart LR"]
    for layer in layers_order:
        tbls = by_layer[layer]
        if not tbls:
            continue
        lines.append(f"    subgraph {layer}")
        for tbl in tbls:
            lines.append(f'        {_node_id(tbl)}["{tbl}"]')
        lines.append("    end")

    for edge in graph.table_edges:
        lines.append(f"    {_node_id(edge.source)} --> {_node_id(edge.target)}")

    return "\n".join(lines)
