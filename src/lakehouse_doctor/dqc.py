"""Schema- and lineage-powered Data Quality Check (DQC) SQL assertion generator."""

from __future__ import annotations

from .models import Catalog, DqcCheck, DqcSuite, LineageGraph, Severity, TableSchema

_METRIC_COL_HINTS = (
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
)


def _partition_where(schema: TableSchema, date_var: str) -> str:
    if not schema.partition_columns:
        return ""
    part_col = schema.partition_columns[0]
    return f"WHERE {part_col} = '{date_var}'"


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

    # Pre-index upstream tables per target from lineage graph
    upstream_by_target: dict[str, list[str]] = {}
    for edge in graph.table_edges:
        upstream_by_target.setdefault(edge.target.lower(), [])
        if edge.source not in upstream_by_target[edge.target.lower()]:
            upstream_by_target[edge.target.lower()].append(edge.source)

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

        # 2. Primary / Unique / Aggregate key uniqueness
        if schema.table_model in {"UNIQUE", "PRIMARY", "AGGREGATE"} and schema.key_columns:
            if len(schema.key_columns) == 1:
                key_expr = schema.key_columns[0]
            else:
                key_expr = f"CONCAT_WS('#', {', '.join(schema.key_columns)})"
            checks.append(
                DqcCheck(
                    check_id=f"DQC_PK_UNIQUE_{schema.name.upper()}",
                    table=tbl,
                    layer=layer,
                    category="uniqueness",
                    title=f"Key uniqueness on ({', '.join(schema.key_columns)})",
                    severity=Severity.CRITICAL,
                    description=f"Ensure zero duplicate keys on `{tbl}` ({schema.table_model} KEY).",
                    sql=(
                        f"SELECT\n"
                        f"    'DQC_PK_UNIQUE_{schema.name.upper()}' AS check_id,\n"
                        f"    '{tbl}' AS table_name,\n"
                        f"    COUNT(*) - COUNT(DISTINCT {key_expr}) AS metric_value,\n"
                        f"    CASE WHEN COUNT(*) = COUNT(DISTINCT {key_expr}) THEN 'PASS' ELSE 'FAIL' END AS status\n"
                        f"FROM {tbl}{where_suffix}"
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

        # 4. Non-negative sanity checks on numeric business metrics
        metric_cols = [
            col.name
            for col in schema.columns.values()
            if col.normalized_type in {"INT", "DECIMAL", "FLOAT"}
            and any(h in col.name.lower() for h in _METRIC_COL_HINTS)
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

        # 5. Upstream-downstream lineage reconciliation
        for up_name in upstream_by_target.get(tbl.lower(), []):
            up_schema = catalog.get(up_name)
            up_where = _partition_where(up_schema, date_var) if up_schema else ""
            up_suffix = f" {up_where}" if up_where else ""
            checks.append(
                DqcCheck(
                    check_id=f"DQC_RECON_{up_name.split('.')[-1].upper()}_TO_{schema.name.upper()}",
                    table=tbl,
                    layer=layer,
                    category="reconciliation",
                    title=f"Lineage reconciliation: {up_name} -> {tbl}",
                    severity=Severity.WARNING,
                    description=f"Verify `{tbl}` received rows whenever upstream `{up_name}` is non-empty on `{date_var}`.",
                    sql=(
                        f"SELECT\n"
                        f"    'DQC_RECON_{up_name.split('.')[-1].upper()}_TO_{schema.name.upper()}' AS check_id,\n"
                        f"    '{tbl}' AS table_name,\n"
                        f"    tgt.cnt - src.cnt AS metric_value,\n"
                        f"    CASE WHEN src.cnt > 0 AND tgt.cnt = 0 THEN 'FAIL' ELSE 'PASS' END AS status\n"
                        f"FROM (SELECT COUNT(*) AS cnt FROM {tbl}{where_suffix}) tgt\n"
                        f"CROSS JOIN (SELECT COUNT(*) AS cnt FROM {up_name}{up_suffix}) src"
                    ),
                )
            )

    return DqcSuite(checks=checks, date_var=date_var)
