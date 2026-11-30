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
    if base in {"DECIMAL", "NUMERIC", "DEC", "NUMBER"}:
        return "DECIMAL"
    if base in {"FLOAT", "DOUBLE", "REAL", "FLOAT4", "FLOAT8"}:
        return "FLOAT"
    if base == "DATE":
        return "DATE"
    if base in {"DATETIME", "DATETIMEV2", "TIMESTAMP", "TIMESTAMP_LTZ", "TIMESTAMPTZ"}:
        return "TIMESTAMP"
    if base in {"BOOLEAN", "BOOL"}:
        return "BOOLEAN"
    if base in {"ARRAY", "MAP", "STRUCT", "JSON", "JSONB", "VARIANT", "HLL", "BITMAP"}:
        return "COMPLEX"
    return "UNKNOWN"


def infer_layer(table_name: str) -> str:
    """Infer warehouse layer (ODS/DWD/DIM/DWS/ADS/OTHER) from table name."""
    bare = table_name.split(".")[-1].lower()
    for prefix, layer in (
        ("ods_", "ODS"),
        ("dwd_", "DWD"),
        ("dim_", "DIM"),
        ("dws_", "DWS"),
        ("ads_", "ADS"),
    ):
        if bare.startswith(prefix):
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

    def to_dict(self) -> dict[str, str]:
        return {
            "source_table": self.source_table,
            "source_column": self.source_column,
            "target_table": self.target_table,
            "target_column": self.target_column,
            "transform": self.transform,
            "file_path": self.file_path,
        }


@dataclass(slots=True)
class LineageGraph:
    """Project-wide table and column lineage graph."""

    tables: list[str] = field(default_factory=list)
    table_edges: list[TableEdge] = field(default_factory=list)
    column_edges: list[ColumnEdge] = field(default_factory=list)
    catalog: Catalog = field(default_factory=Catalog)

    def to_dict(self) -> dict[str, Any]:
        nodes = []
        for tbl in self.tables:
            schema = self.catalog.get(tbl)
            nodes.append(
                {
                    "id": tbl,
                    "layer": infer_layer(tbl),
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "layer": self.layer,
            "hop": self.hop,
            "column": self.column,
            "path": self.path,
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
