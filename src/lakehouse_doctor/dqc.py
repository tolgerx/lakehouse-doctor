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
_ACRONYM_BOUNDARY_RE = re.compile(r"([A-Z])([A-Z][a-z])")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")


def _split_col_tokens(col_name: str) -> set[str]:
    spaced = _ACRONYM_BOUNDARY_RE.sub(r"\1_\2", col_name)
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", spaced)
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


def _build_check(
    schema: TableSchema,
    kind: str,
    category: str,
    title: str,
    description: str,
    metric: str,
    success: str,
    source: str,
    severity: Severity = Severity.CRITICAL,
) -> DqcCheck:
    check_id = f"DQC_{kind}_{schema.full_name.upper()}"
    sql = (
        f"SELECT\n"
        f"    '{check_id}' AS check_id,\n"
        f"    '{schema.full_name}' AS table_name,\n"
        f"    {metric} AS metric_value,\n"
        f"    CASE WHEN {success} THEN 'PASS' ELSE 'FAIL' END AS status\n"
        f"FROM {source}"
    )
    return DqcCheck(
        check_id, schema.full_name, schema.layer, category, title, severity, sql, description
    )


def generate_dqc(
    catalog: Catalog,
    graph: LineageGraph | None = None,
    target_table: str | None = None,
    date_var: str = "${biz_date}",
) -> DqcSuite:
    """Generate single-table starter DQC SQL assertions from catalog schemas."""
    if target_table:
        schema, _, _ = catalog.resolve(target_table)
        tables = [schema] if schema is not None else []
    else:
        tables = catalog.all_tables()

    checks: list[DqcCheck] = []
    for schema in tables:
        tbl = schema.full_name
        source = f"{tbl} {_partition_where(schema, date_var)}".rstrip()
        checks.append(
            _build_check(
                schema,
                "ROW_COUNT",
                "freshness",
                "Partition row count > 0",
                f"Verify `{tbl}` is non-empty for partition `{date_var}`.",
                "COUNT(*)",
                "COUNT(*) > 0",
                source,
            )
        )

        if schema.table_model in {"UNIQUE", "PRIMARY", "AGGREGATE"} and schema.key_columns:
            keys = ", ".join(schema.key_columns)
            checks.append(
                _build_check(
                    schema,
                    "PK_UNIQUE",
                    "uniqueness",
                    f"Key uniqueness on ({keys})",
                    f"Ensure zero duplicate keys on `{tbl}` ({schema.table_model} KEY).",
                    "COALESCE(SUM(dup_cnt - 1), 0)",
                    "COUNT(*) = 0",
                    f"(\n    SELECT {keys}, COUNT(*) AS dup_cnt\n"
                    f"    FROM {source}\n    GROUP BY {keys}\n    HAVING COUNT(*) > 1\n) dup_keys",
                )
            )

        key_set = {key.lower() for key in schema.key_columns}
        required = [
            col.name
            for col in schema.columns.values()
            if not col.nullable or col.name.lower() in key_set
        ]
        if required:
            condition = " OR ".join(f"{col} IS NULL" for col in required)
            metric = f"COALESCE(SUM(CASE WHEN {condition} THEN 1 ELSE 0 END), 0)"
            checks.append(
                _build_check(
                    schema,
                    "NOT_NULL",
                    "null_rate",
                    f"Zero NULLs on required columns ({', '.join(required)})",
                    f"Verify required/key columns on `{tbl}` contain zero NULL values.",
                    metric,
                    f"{metric} = 0",
                    source,
                )
            )

        metrics = [
            col.name
            for col in schema.columns.values()
            if _is_non_negative_metric_col(col.name, col.normalized_type)
        ]
        if metrics:
            condition = " OR ".join(f"{col} < 0" for col in metrics)
            metric = f"COALESCE(SUM(CASE WHEN {condition} THEN 1 ELSE 0 END), 0)"
            checks.append(
                _build_check(
                    schema,
                    "NON_NEGATIVE",
                    "non_negative",
                    f"Non-negative metrics ({', '.join(metrics)})",
                    f"Ensure numeric business metrics on `{tbl}` are non-negative.",
                    metric,
                    f"{metric} = 0",
                    source,
                    Severity.WARNING,
                )
            )

    return DqcSuite(checks=checks, date_var=date_var)
