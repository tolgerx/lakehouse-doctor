"""Core domain models for lakehouse-doctor."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from sqlglot import exp


class Severity(str, Enum):
    """Severity level for SQL audit diagnostics."""

    CRITICAL = "CRITICAL"
    WARNING = "WARNING"
    INFO = "INFO"


SEVERITY_ORDER: dict[Severity, int] = {
    Severity.CRITICAL: 0,
    Severity.WARNING: 1,
    Severity.INFO: 2,
}


def normalize_type_family(raw_type: str) -> str:
    """Map a SQL data type string into a canonical type family for comparison."""
    cleaned = raw_type.strip().upper()
    base = cleaned.split("(")[0].split("<")[0].strip()

    if base in {
        "STRING",
        "VARCHAR",
        "CHAR",
        "TEXT",
        "NVARCHAR",
        "NCHAR",
        "CLOB",
    }:
        return "STRING"
    if base in {
        "TINYINT",
        "SMALLINT",
        "INT",
        "INTEGER",
        "BIGINT",
        "LARGEINT",
        "INT2",
        "INT4",
        "INT8",
    }:
        return "INT"
    if base in {"DECIMAL", "DECIMALV3", "NUMERIC", "DEC", "NUMBER"}:
        return "DECIMAL"
    if base in {"FLOAT", "DOUBLE", "REAL", "FLOAT4", "FLOAT8"}:
        return "FLOAT"
    if base in {"DATE", "DATEV2"}:
        return "DATE"
    if base in {"DATETIME", "DATETIMEV2", "TIMESTAMP", "TIMESTAMP_LTZ", "TIMESTAMPTZ"}:
        return "TIMESTAMP"
    if base in {"BOOLEAN", "BOOL"}:
        return "BOOLEAN"
    if base in {"ARRAY", "MAP", "STRUCT", "JSON", "JSONB", "VARIANT", "HLL", "BITMAP"}:
        return "COMPLEX"
    return "UNKNOWN"


def infer_layer(table_name: str) -> str:
    """Infer warehouse layer (ODS/DWD/DIM/DWS/ADS/OTHER) from table name or database prefix."""
    layers = (
        ("ods", "ODS"),
        ("dwd", "DWD"),
        ("dim", "DIM"),
        ("dws", "DWS"),
        ("ads", "ADS"),
    )
    parts = [p.strip("`\" ").lower() for p in table_name.split(".") if p.strip("`\" ")]
    bare = parts[-1] if parts else ""
    for tag, layer in layers:
        if bare.startswith(f"{tag}_"):
            return layer
    if len(parts) >= 2:
        db = parts[-2]
        for tag, layer in layers:
            if db == tag or db.startswith(f"{tag}_") or db.endswith(f"_{tag}"):
                return layer
    return "OTHER"


@dataclass(slots=True)
class ColumnInfo:
    """Metadata for a single table column extracted from DDL."""

    name: str
    data_type: str
    normalized_type: str
    comment: str | None = None
    nullable: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "data_type": self.data_type,
            "normalized_type": self.normalized_type,
            "comment": self.comment,
            "nullable": self.nullable,
        }


@dataclass(slots=True)
class TableSchema:
    """Offline schema definition for a warehouse/lakehouse table."""

    name: str
    database: str | None = None
    engine: str = "generic"  # doris | starrocks | paimon | flink | generic
    table_model: str = "UNKNOWN"  # DUPLICATE | UNIQUE | AGGREGATE | PRIMARY | UNKNOWN
    columns: dict[str, ColumnInfo] = field(default_factory=dict)
    key_columns: list[str] = field(default_factory=list)
    partition_columns: list[str] = field(default_factory=list)
    bucket_columns: list[str] = field(default_factory=list)
    bucket_count: int | str | None = None
    properties: dict[str, str] = field(default_factory=dict)
    comment: str | None = None
    source_file: str = ""
    start_line: int = 1
    raw_sql: str = ""

    @property
    def full_name(self) -> str:
        return f"{self.database}.{self.name}" if self.database else self.name

    @property
    def layer(self) -> str:
        return infer_layer(self.name)

    def get_column(self, col_name: str) -> ColumnInfo | None:
        key = col_name.strip("`\" ").lower()
        for existing_name, info in self.columns.items():
            if existing_name.lower() == key:
                return info
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "database": self.database,
            "full_name": self.full_name,
            "layer": self.layer,
            "engine": self.engine,
            "table_model": self.table_model,
            "columns": [c.to_dict() for c in self.columns.values()],
            "key_columns": self.key_columns,
            "partition_columns": self.partition_columns,
            "bucket_columns": self.bucket_columns,
            "bucket_count": self.bucket_count,
            "properties": self.properties,
            "comment": self.comment,
            "source_file": self.source_file,
            "start_line": self.start_line,
        }


@dataclass(slots=True)
class Catalog:
    """In-memory offline metadata catalog built from project DDL files."""

    tables: dict[str, TableSchema] = field(default_factory=dict)

    def add(self, schema: TableSchema) -> None:
        self.tables[schema.full_name.lower()] = schema

    def get(self, table_name: str) -> TableSchema | None:
        key = table_name.strip("`\" ").lower()
        if key in self.tables:
            return self.tables[key]
        bare = key.split(".")[-1]
        if bare in self.tables:
            return self.tables[bare]
        for full_key, schema in self.tables.items():
            if full_key.split(".")[-1] == bare:
                return schema
        return None

    def all_tables(self) -> list[TableSchema]:
        return sorted(self.tables.values(), key=lambda t: (t.source_file, t.start_line, t.name))

    def to_dict(self) -> dict[str, Any]:
        return {
            "table_count": len(self.tables),
            "tables": [t.to_dict() for t in self.all_tables()],
        }


@dataclass(slots=True)
class ParsedStatement:
    """A single SQL statement with source coordinates and optional AST."""

    sql: str
    expression: exp.Expression | None
    file_path: str
    start_line: int
    end_line: int
    dialect: str
    parse_error: str | None = None
    suppressions: Any = None
    _ddl_cache_sql: str | None = None
    _ddl_cache_val: Any = None


@dataclass(slots=True)
class Diagnostic:
    """An individual SQL audit finding."""

    rule_id: str
    severity: Severity
    title: str
    message: str
    suggestion: str
    file_path: str
    line: int
    sql_snippet: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity.value,
            "title": self.title,
            "message": self.message,
            "suggestion": self.suggestion,
            "file_path": self.file_path,
            "line": self.line,
            "sql_snippet": self.sql_snippet,
        }


@dataclass(frozen=True, slots=True)
class TableEdge:
    """Directed table-level lineage edge."""

    source: str
    target: str
    file_path: str

    def to_dict(self) -> dict[str, str]:
        return {
            "source": self.source,
            "target": self.target,
            "file_path": self.file_path,
        }


@dataclass(frozen=True, slots=True)
class ColumnEdge:
    """Directed column-level lineage edge with transformation expression."""

    source_table: str
    source_column: str
    target_table: str
    target_column: str
    transform: str
    file_path: str
    edge_type: str = "DIRECT"  # DIRECT | DERIVED | FILTER

    def to_dict(self) -> dict[str, str]:
        return {
            "source_table": self.source_table,
            "source_column": self.source_column,
            "target_table": self.target_table,
            "target_column": self.target_column,
            "transform": self.transform,
            "file_path": self.file_path,
            "edge_type": self.edge_type,
        }


@dataclass(slots=True)
class LineageGraph:
    """Project-wide table and column lineage graph."""

    tables: list[str] = field(default_factory=list)
    table_edges: list[TableEdge] = field(default_factory=list)
    column_edges: list[ColumnEdge] = field(default_factory=list)
    catalog: Catalog = field(default_factory=Catalog)
    views: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        view_set = set(self.views)
        nodes = []
        for tbl in self.tables:
            schema = self.catalog.get(tbl)
            nodes.append(
                {
                    "id": tbl,
                    "layer": infer_layer(tbl),
                    "is_view": tbl in view_set,
                    "engine": schema.engine if schema else "unknown",
                    "table_model": schema.table_model if schema else "UNKNOWN",
                    "columns": [c.to_dict() for c in schema.columns.values()] if schema else [],
                    "partition_columns": schema.partition_columns if schema else [],
                    "bucket_columns": schema.bucket_columns if schema else [],
                    "bucket_count": schema.bucket_count if schema else None,
                    "comment": schema.comment if schema else None,
                }
            )
        return {
            "nodes": nodes,
            "table_edges": [e.to_dict() for e in self.table_edges],
            "column_edges": [e.to_dict() for e in self.column_edges],
        }


@dataclass(slots=True)
class ImpactNode:
    """Affected downstream or upstream node with hop distance and path."""

    table: str
    layer: str
    hop: int
    column: str | None = None
    path: list[str] = field(default_factory=list)
    edge_type: str = ""
    is_view: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "layer": self.layer,
            "hop": self.hop,
            "column": self.column,
            "path": self.path,
            "edge_type": self.edge_type,
            "is_view": self.is_view,
        }


@dataclass(slots=True)
class ImpactResult:
    """Result of table-level or column-level impact analysis."""

    root: str
    direction: str
    column: str | None = None
    affected: list[ImpactNode] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        by_layer: dict[str, int] = {}
        for item in self.affected:
            by_layer[item.layer] = by_layer.get(item.layer, 0) + 1
        return {
            "root": self.root,
            "column": self.column,
            "direction": self.direction,
            "total_affected": len(self.affected),
            "by_layer": by_layer,
            "affected": [a.to_dict() for a in self.affected],
        }


@dataclass(slots=True)
class MetricStats:
    """Aggregated operator metric statistics across fragment/pipeline instances."""

    sum_val: float | None = None
    avg_val: float | None = None
    max_val: float | None = None
    min_val: float | None = None

    def to_dict(self) -> dict[str, float | None]:
        return {
            "sum": self.sum_val,
            "avg": self.avg_val,
            "max": self.max_val,
            "min": self.min_val,
        }


@dataclass(slots=True)
class OperatorNode:
    """Parsed execution operator node from a Doris or StarRocks Query Profile."""

    name: str
    operator_id: str = ""
    fragment: str = ""
    pipeline: str = ""
    instance_num: int = 1
    distribution: str = ""
    table_name: str = ""
    exec_time_ms: MetricStats = field(default_factory=MetricStats)
    wait_time_ms: MetricStats = field(default_factory=MetricStats)
    rows_read: MetricStats = field(default_factory=MetricStats)
    rows_returned: MetricStats = field(default_factory=MetricStats)
    peak_mem_bytes: MetricStats = field(default_factory=MetricStats)
    spill_bytes: float = 0.0
    build_rows: MetricStats = field(default_factory=MetricStats)
    probe_rows: MetricStats = field(default_factory=MetricStats)
    input_rows: MetricStats = field(default_factory=MetricStats)
    tablets_num: int = 0
    spill_time_ms: float = 0.0
    raw_metrics: dict[str, str] = field(default_factory=dict)
    time_share_pct: float = 0.0
    time_skew_ratio: float = 1.0
    row_skew_ratio: float = 1.0
    scan_selectivity: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "operator_id": self.operator_id,
            "fragment": self.fragment,
            "pipeline": self.pipeline,
            "instance_num": self.instance_num,
            "distribution": self.distribution,
            "table_name": self.table_name,
            "exec_time_ms": self.exec_time_ms.to_dict(),
            "wait_time_ms": self.wait_time_ms.to_dict(),
            "rows_read": self.rows_read.to_dict(),
            "rows_returned": self.rows_returned.to_dict(),
            "peak_mem_bytes": self.peak_mem_bytes.to_dict(),
            "spill_bytes": self.spill_bytes,
            "time_share_pct": round(self.time_share_pct, 2),
            "time_skew_ratio": round(self.time_skew_ratio, 2),
            "row_skew_ratio": round(self.row_skew_ratio, 2),
            "scan_selectivity": (
                round(self.scan_selectivity, 4) if self.scan_selectivity is not None else None
            ),
        }


@dataclass(slots=True)
class ProfileFinding:
    """Diagnostic finding discovered inside a Query Profile."""

    rule_id: str
    severity: Severity
    title: str
    operator: str
    fragment: str
    message: str
    suggestion: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity.value,
            "title": self.title,
            "operator": self.operator,
            "fragment": self.fragment,
            "message": self.message,
            "suggestion": self.suggestion,
        }


@dataclass(slots=True)
class ProfileReport:
    """Parsed and diagnosed Doris / StarRocks Query Profile report."""

    query_id: str = ""
    engine: str = "doris"
    total_time_ms: float = 0.0
    execution_time_ms: float = 0.0
    sql_statement: str = ""
    operators: list[OperatorNode] = field(default_factory=list)
    findings: list[ProfileFinding] = field(default_factory=list)
    raw_char_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "engine": self.engine,
            "total_time_ms": round(self.total_time_ms, 2),
            "execution_time_ms": round(self.execution_time_ms, 2),
            "sql_statement": self.sql_statement,
            "operator_count": len(self.operators),
            "finding_count": len(self.findings),
            "findings": [f.to_dict() for f in self.findings],
            "operators": [op.to_dict() for op in self.operators],
        }

    def to_ai_summary_dict(self) -> dict[str, Any]:
        """Return a token-compressed structured summary tailored for LLM / AI Agents."""
        import json

        top_ops = sorted(
            self.operators,
            key=lambda o: (o.exec_time_ms.max_val or o.exec_time_ms.avg_val or 0.0),
            reverse=True,
        )[:5]
        payload: dict[str, Any] = {
            "query_id": self.query_id,
            "engine": self.engine,
            "total_time_ms": round(self.total_time_ms, 2),
            "execution_time_ms": round(self.execution_time_ms, 2),
            "sql_statement": self.sql_statement,
            "findings": [f.to_dict() for f in self.findings],
            "top_bottleneck_operators": [
                {
                    "name": op.name,
                    "operator_id": op.operator_id,
                    "fragment": op.fragment,
                    "distribution": op.distribution,
                    "table_name": op.table_name,
                    "max_time_ms": op.exec_time_ms.max_val,
                    "avg_time_ms": op.exec_time_ms.avg_val,
                    "time_share_pct": round(op.time_share_pct, 2),
                    "time_skew_ratio": round(op.time_skew_ratio, 2),
                    "row_skew_ratio": round(op.row_skew_ratio, 2),
                    "peak_mem_max_bytes": op.peak_mem_bytes.max_val,
                    "scan_selectivity": (
                        round(op.scan_selectivity, 4)
                        if op.scan_selectivity is not None
                        else None
                    ),
                }
                for op in top_ops
            ],
        }
        compact_len = len(json.dumps(payload, ensure_ascii=False))
        compression_ratio = (
            round(1.0 - (compact_len / self.raw_char_count), 4)
            if self.raw_char_count > 0
            else 0.0
        )
        payload["compression_stats"] = {
            "raw_chars": self.raw_char_count,
            "summary_chars": compact_len,
            "compression_ratio": compression_ratio,
        }
        return payload


@dataclass(slots=True)
class OperatorDiff:
    """Execution metric comparison for a matched operator between two profiles."""

    key: str
    name: str
    operator_id: str
    fragment: str
    before_ms: float | None = None
    after_ms: float | None = None
    delta_ms: float | None = None
    delta_pct: float | None = None
    before_mem_bytes: float | None = None
    after_mem_bytes: float | None = None
    before_skew: float | None = None
    after_skew: float | None = None
    status: str = "unchanged"  # improved | regressed | unchanged | added | removed

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "operator_id": self.operator_id,
            "fragment": self.fragment,
            "before_ms": round(self.before_ms, 2) if self.before_ms is not None else None,
            "after_ms": round(self.after_ms, 2) if self.after_ms is not None else None,
            "delta_ms": round(self.delta_ms, 2) if self.delta_ms is not None else None,
            "delta_pct": round(self.delta_pct, 2) if self.delta_pct is not None else None,
            "before_mem_bytes": self.before_mem_bytes,
            "after_mem_bytes": self.after_mem_bytes,
            "before_skew": round(self.before_skew, 2) if self.before_skew is not None else None,
            "after_skew": round(self.after_skew, 2) if self.after_skew is not None else None,
            "status": self.status,
        }


@dataclass(slots=True)
class ProfileDiffReport:
    """Before/after comparison report across two Query Profiles."""

    before_query_id: str = ""
    after_query_id: str = ""
    engine: str = "doris"
    before_total_ms: float = 0.0
    after_total_ms: float = 0.0
    delta_total_ms: float = 0.0
    speedup_ratio: float | None = None
    resolved_findings: list[ProfileFinding] = field(default_factory=list)
    new_findings: list[ProfileFinding] = field(default_factory=list)
    persisting_findings: list[ProfileFinding] = field(default_factory=list)
    operator_diffs: list[OperatorDiff] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "before_query_id": self.before_query_id,
            "after_query_id": self.after_query_id,
            "engine": self.engine,
            "before_total_ms": round(self.before_total_ms, 2),
            "after_total_ms": round(self.after_total_ms, 2),
            "delta_total_ms": round(self.delta_total_ms, 2),
            "speedup_ratio": round(self.speedup_ratio, 2) if self.speedup_ratio is not None else None,
            "resolved_findings": [f.to_dict() for f in self.resolved_findings],
            "new_findings": [f.to_dict() for f in self.new_findings],
            "persisting_findings": [f.to_dict() for f in self.persisting_findings],
            "operator_diffs": [d.to_dict() for d in self.operator_diffs],
        }


@dataclass(slots=True)
class DqcCheck:
    """Generated Data Quality Check (DQC) SQL assertion."""

    check_id: str
    table: str
    layer: str
    category: str  # freshness | uniqueness | null_rate | non_negative | reconciliation
    title: str
    severity: Severity
    sql: str
    description: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "table": self.table,
            "layer": self.layer,
            "category": self.category,
            "title": self.title,
            "severity": self.severity.value,
            "description": self.description,
            "sql": self.sql,
        }


@dataclass(slots=True)
class DqcSuite:
    """Collection of generated DQC assertion queries."""

    checks: list[DqcCheck] = field(default_factory=list)
    date_var: str = "${biz_date}"

    def to_sql(self) -> str:
        lines = [
            "-- Generated by lakehouse-doctor (lh-doctor dqc)",
            f"-- Partition date variable: {self.date_var}",
            f"-- Total checks: {len(self.checks)}",
            "",
        ]
        for chk in self.checks:
            lines.append(
                f"-- [{chk.severity.value}] {chk.check_id} ({chk.layer}.{chk.table} | {chk.category}): {chk.title}"
            )
            lines.append(f"-- {chk.description}")
            lines.append(chk.sql.rstrip(";") + ";")
            lines.append("")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        by_category: dict[str, int] = {}
        for chk in self.checks:
            by_category[chk.category] = by_category.get(chk.category, 0) + 1
        return {
            "date_var": self.date_var,
            "total_checks": len(self.checks),
            "by_category": by_category,
            "checks": [c.to_dict() for c in self.checks],
        }
