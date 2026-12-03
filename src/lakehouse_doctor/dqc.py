"""Schema- and lineage-powered Data Quality Check (DQC) SQL assertion generator."""

from __future__ import annotations

import re

from .models import Catalog, DqcCheck, DqcSuite, LineageGraph, Severity, TableSchema

_NON_NEGATIVE_METRIC_TOKENS = {
    "amount",
    "amt",
    "gmv",
    "price",
    "revenue",
    "cost",
    "fee",
    "cnt",
    "count",
    "qty",
    "quantity",
    "volume",
    "pv",
    "uv",
}
_ALLOW_NEGATIVE_TOKENS = {
    "discount",
    "diff",
    "delta",
    "change",
    "profit",
    "margin",
    "refund",
    "offset",
    "variance",
    "pnl",
    "net",
}
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")


def _split_col_tokens(col_name: str) -> set[str]:
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", col_name)
    return {tok for tok in spaced.lower().split("_") if tok}


def _is_non_negative_metric_col(col_name: str, normalized_type: str) -> bool:
    if normalized_type not in {"INT", "DECIMAL", "FLOAT"}:
        return False
    tokens = _split_col_tokens(col_name)
    if tokens & _ALLOW_NEGATIVE_TOKENS:
        return False
    return bool(tokens & _NON_NEGATIVE_METRIC_TOKENS)


def _partition_where(schema: TableSchema, date_var: str) -> str:
    if not schema.partition_columns:
        return ""
    part_col = schema.partition_columns[0]
    return f"WHERE {part_col} = '{date_var}'"


def _same_grain_source(
    target: TableSchema, catalog: Catalog, graph: LineageGraph,
) -> TableSchema | None:
    source_name = graph.row_preserving_overwrites.get(target.full_name.lower())
    source = catalog.get(source_name) if source_name is not None else None
    unique_models = {"UNIQUE", "PRIMARY"}
    if (
        source is None
        or target.table_model not in unique_models
        or source.table_model not in unique_models
        or not target.key_columns
        or not source.key_columns
        or len(target.partition_columns) > 1
        or len(target.partition_columns) != len(source.partition_columns)
    ):
        return None

    pair = {source.full_name.lower(), target.full_name.lower()}
    if any(str(conflict.get("table", "")).lower() in pair for conflict in catalog.schema_conflicts):
        return None

    direct = {
        edge.target_column.lower(): edge.source_column.lower()
        for edge in graph.column_edges
        if edge.edge_type == "DIRECT"
        and edge.target_table.lower() == target.full_name.lower()
        and edge.source_table.lower() == source.full_name.lower()
    }
    target_keys = {key.lower() for key in target.key_columns}
    target_partitions = {p.lower() for p in target.partition_columns}
    if (
        {direct.get(key) for key in target_keys} != {key.lower() for key in source.key_columns}
        or {direct.get(p) for p in target_partitions} != {p.lower() for p in source.partition_columns}
    ):
        return None
    for column in target_keys | target_partitions:
        dst_col = target.get_column(column)
        src_col = source.get_column(direct[column])
        if not dst_col or not src_col or (
            re.sub(r"\s+", "", dst_col.data_type.upper()) != re.sub(r"\s+", "", src_col.data_type.upper())
            or dst_col.nullable != src_col.nullable
        ):
            return None
    return source


def generate_dqc(
    catalog: Catalog,
    graph: LineageGraph,
    target_table: str | None = None,
    date_var: str = "${biz_date}",
) -> DqcSuite:
    """Generate runnable DQC SQL assertions from catalog schemas and lineage edges."""
    tables = catalog.all_tables()
    if target_table:
        wanted = target_table.strip("`\" ").lower()
        tables = [
            t
            for t in tables
            if t.full_name.lower() == wanted or t.name.lower() == wanted
        ]

    checks: list[DqcCheck] = []

    for schema in tables:
        tbl = schema.full_name
        layer = schema.layer
        where_clause = _partition_where(schema, date_var)
        where_suffix = f" {where_clause}" if where_clause else ""

        # 1. Freshness / non-empty partition row count
        checks.append(
            DqcCheck(
                check_id=f"DQC_ROW_COUNT_{schema.name.upper()}",
                table=tbl,
                layer=layer,
                category="freshness",
                title="Partition row count > 0",
                severity=Severity.CRITICAL,
                description=f"Verify `{tbl}` is non-empty for partition `{date_var}`.",
                sql=(
                    f"SELECT\n"
                    f"    'DQC_ROW_COUNT_{schema.name.upper()}' AS check_id,\n"
                    f"    '{tbl}' AS table_name,\n"
                    f"    COUNT(*) AS metric_value,\n"
                    f"    CASE WHEN COUNT(*) > 0 THEN 'PASS' ELSE 'FAIL' END AS status\n"
                    f"FROM {tbl}{where_suffix}"
                ),
            )
        )

        # 2. Primary / Unique / Aggregate key uniqueness (GROUP BY avoids delimiter collisions & NULL traps)
        if schema.table_model in {"UNIQUE", "PRIMARY", "AGGREGATE"} and schema.key_columns:
            key_cols_sql = ", ".join(schema.key_columns)
            checks.append(
                DqcCheck(
                    check_id=f"DQC_PK_UNIQUE_{schema.name.upper()}",
                    table=tbl,
                    layer=layer,
                    category="uniqueness",
                    title=f"Key uniqueness on ({key_cols_sql})",
                    severity=Severity.CRITICAL,
                    description=f"Ensure zero duplicate keys on `{tbl}` ({schema.table_model} KEY).",
                    sql=(
                        f"SELECT\n"
                        f"    'DQC_PK_UNIQUE_{schema.name.upper()}' AS check_id,\n"
                        f"    '{tbl}' AS table_name,\n"
                        f"    COALESCE(SUM(dup_cnt - 1), 0) AS metric_value,\n"
                        f"    CASE WHEN COUNT(*) = 0 THEN 'PASS' ELSE 'FAIL' END AS status\n"
                        f"FROM (\n"
                        f"    SELECT {key_cols_sql}, COUNT(*) AS dup_cnt\n"
                        f"    FROM {tbl}{where_suffix}\n"
                        f"    GROUP BY {key_cols_sql}\n"
                        f"    HAVING COUNT(*) > 1\n"
                        f") dup_keys"
                    ),
                )
            )

        # 3. Non-NULL checks for NOT NULL and key columns
        key_set = {k.lower() for k in schema.key_columns}
        required_cols = [
            col.name
            for col in schema.columns.values()
            if (not col.nullable) or (col.name.lower() in key_set)
        ]
        if required_cols:
            null_cond = " OR ".join(f"{c} IS NULL" for c in required_cols)
            checks.append(
                DqcCheck(
                    check_id=f"DQC_NOT_NULL_{schema.name.upper()}",
                    table=tbl,
                    layer=layer,
                    category="null_rate",
                    title=f"Zero NULLs on required columns ({', '.join(required_cols)})",
                    severity=Severity.CRITICAL,
                    description=f"Verify required/key columns on `{tbl}` contain zero NULL values.",
                    sql=(
                        f"SELECT\n"
                        f"    'DQC_NOT_NULL_{schema.name.upper()}' AS check_id,\n"
                        f"    '{tbl}' AS table_name,\n"
                        f"    SUM(CASE WHEN {null_cond} THEN 1 ELSE 0 END) AS metric_value,\n"
                        f"    CASE WHEN SUM(CASE WHEN {null_cond} THEN 1 ELSE 0 END) = 0 THEN 'PASS' ELSE 'FAIL' END AS status\n"
                        f"FROM {tbl}{where_suffix}"
                    ),
                )
            )

        # 4. Non-negative sanity checks on numeric business metrics (token-boundary matched)
        metric_cols = [
            col.name
            for col in schema.columns.values()
            if _is_non_negative_metric_col(col.name, col.normalized_type)
        ]
        if metric_cols:
            neg_cond = " OR ".join(f"{c} < 0" for c in metric_cols)
            checks.append(
                DqcCheck(
                    check_id=f"DQC_NON_NEGATIVE_{schema.name.upper()}",
                    table=tbl,
                    layer=layer,
                    category="non_negative",
                    title=f"Non-negative metrics ({', '.join(metric_cols)})",
                    severity=Severity.WARNING,
                    description=f"Ensure numeric business metrics on `{tbl}` are non-negative.",
                    sql=(
                        f"SELECT\n"
                        f"    'DQC_NON_NEGATIVE_{schema.name.upper()}' AS check_id,\n"
                        f"    '{tbl}' AS table_name,\n"
                        f"    SUM(CASE WHEN {neg_cond} THEN 1 ELSE 0 END) AS metric_value,\n"
                        f"    CASE WHEN SUM(CASE WHEN {neg_cond} THEN 1 ELSE 0 END) = 0 THEN 'PASS' ELSE 'FAIL' END AS status\n"
                        f"FROM {tbl}{where_suffix}"
                    ),
                )
            )

        # Equality is meaningful only for a full overwrite that preserves keys and partitions.
        up = _same_grain_source(schema, catalog, graph)
        if up is not None:
            up_name = up.full_name
            up_where = _partition_where(up, date_var)
            up_suffix = f" {up_where}" if up_where else ""
            check_id = f"DQC_RECON_{up.name.upper()}_TO_{schema.name.upper()}"
            partition = f" for partition {date_var!r}" if schema.partition_columns else ""
            checks.append(
                DqcCheck(
                    check_id=check_id,
                    table=tbl,
                    layer=layer,
                    category="reconciliation",
                    title=f"Overwrite row count matches {up_name}",
                    severity=Severity.WARNING,
                    description=f"Verify equal row counts after the full overwrite of {tbl!r} from {up_name!r}{partition}.",
                    sql=(
                        f"SELECT\n"
                        f"    '{check_id}' AS check_id,\n"
                        f"    '{tbl}' AS table_name,\n"
                        f"    tgt.cnt - src.cnt AS metric_value,\n"
                        f"    CASE WHEN tgt.cnt = src.cnt THEN 'PASS' ELSE 'FAIL' END AS status\n"
                        f"FROM (SELECT COUNT(*) AS cnt FROM {tbl}{where_suffix}) tgt\n"
                        f"CROSS JOIN (SELECT COUNT(*) AS cnt FROM {up_name}{up_suffix}) src"
                    ),
                )
            )

    return DqcSuite(checks=checks, date_var=date_var)
