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


def format_table_ref(tbl: exp.Table) -> str:
    """Format an `exp.Table` preserving catalog, db, and table segments when present."""
    parts = [p for p in (tbl.catalog, tbl.db, tbl.name) if p]
    return ".".join(parts)


def infer_layer(table_name: str) -> str:
    """Infer warehouse layer (ODS/DWD/DIM/DWS/ADS/OTHER) from database prefix or table name."""
    layers = (
        ("ods", "ODS"),
        ("dwd", "DWD"),
        ("dim", "DIM"),
        ("dws", "DWS"),
        ("ads", "ADS"),
    )
    parts = [p.strip('`" ').lower() for p in table_name.split(".") if p.strip('`" ')]
    if len(parts) >= 2:
        db = parts[-2]
        for tag, layer in layers:
            if db == tag or db.startswith(f"{tag}_") or db.endswith(f"_{tag}"):
                return layer
    bare = parts[-1] if parts else ""
    for tag, layer in layers:
        if bare.startswith(f"{tag}_"):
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
    catalog_name: str | None = None
    _col_index: dict[str, ColumnInfo] | None = field(default=None, repr=False, compare=False)

    @property
    def full_name(self) -> str:
        return ".".join(p for p in (self.catalog_name, self.database, self.name) if p)

    @property
    def layer(self) -> str:
        return infer_layer(self.full_name)

    def get_column(self, col_name: str) -> ColumnInfo | None:
        idx = self._col_index
        if idx is None or len(idx) != len(self.columns):
            idx = {k.lower(): v for k, v in self.columns.items()}
            self._col_index = idx
        return idx.get(col_name.strip('`" ').lower())

    def clone(self) -> TableSchema:
        """Return an independent copy so ALTER TABLE mutations never leak across caches."""
        return TableSchema(
            name=self.name,
            database=self.database,
            engine=self.engine,
            table_model=self.table_model,
            columns={
                k: ColumnInfo(
                    name=v.name,
                    data_type=v.data_type,
                    normalized_type=v.normalized_type,
                    comment=v.comment,
                    nullable=v.nullable,
                )
                for k, v in self.columns.items()
            },
            key_columns=list(self.key_columns),
            partition_columns=list(self.partition_columns),
            bucket_columns=list(self.bucket_columns),
            bucket_count=self.bucket_count,
            properties=dict(self.properties),
            comment=self.comment,
            source_file=self.source_file,
            start_line=self.start_line,
            raw_sql=self.raw_sql,
            catalog_name=self.catalog_name,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "catalog_name": self.catalog_name,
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
    schema_conflicts: list[dict[str, Any]] = field(default_factory=list)

    def add(self, schema: TableSchema) -> None:
        self.tables[schema.full_name.lower()] = schema

    def resolve(self, table_name: str) -> tuple[TableSchema | None, str, list[str]]:
        """Resolve `table_name` cleanly; return `(schema, status, candidates)`.

        Status is one of `'exact'`, `'ambiguous'`, or `'missing'`. Qualified lookups (`db.tbl` or
        `cat.db.tbl`) never silently fall back to an unrelated database or catalog.
        """
        parts = [p.strip("`\"' ").lower() for p in table_name.split(".") if p.strip("`\"' ")]
        if not parts:
            return None, "missing", []

        key = ".".join(parts)
        if key in self.tables:
            schema = self.tables[key]
            return schema, "exact", [schema.full_name]

        # Strip template placeholder segments (`__lh_var__` from `${db}.tbl`) before matching
        real_parts = [p for p in parts if p != "__lh_var__"]
        if not real_parts:
            return None, "missing", []

        if len(real_parts) >= 3:
            real_key = ".".join(real_parts)
            if real_key in self.tables:
                schema = self.tables[real_key]
                return schema, "exact", [schema.full_name]
            return None, "missing", []

        if len(real_parts) == 2:
            db_part, tbl_part = real_parts
            matches = [
                s
                for s in self.tables.values()
                if s.database and s.database.lower() == db_part and s.name.lower() == tbl_part
            ]
            if not matches and "__lh_var__" in parts:
                matches = [s for s in self.tables.values() if s.name.lower() == tbl_part]
            if not matches:
                # Only match unscoped (schema-less) DDLs when no explicit-db DDL conflicts (e.g. `USE db` / dbt `source()`)
                explicit_scoped = [
                    s
                    for s in self.tables.values()
                    if s.name.lower() == tbl_part and (s.database or s.catalog_name)
                ]
                if not explicit_scoped:
                    matches = [
                        s
                        for s in self.tables.values()
                        if not s.database and not s.catalog_name and s.name.lower() == tbl_part
                    ]
        else:
            tbl_part = real_parts[0]
            matches = [s for s in self.tables.values() if s.name.lower() == tbl_part]

        if len(matches) == 1:
            return matches[0], "exact", [matches[0].full_name]
        if len(matches) > 1:
            return None, "ambiguous", sorted(m.full_name for m in matches)
        return None, "missing", []

    def resolve_in_context(
        self,
        table_name: str,
        default_catalog: str | None = None,
        default_database: str | None = None,
    ) -> tuple[TableSchema | None, str, list[str]]:
        """Resolve `table_name` respecting active `USE` / `USE CATALOG` session defaults."""
        parts = [p.strip("`\"' ").lower() for p in table_name.split(".") if p.strip("`\"' ")]
        if not parts:
            return None, "missing", []

        real_parts = [p for p in parts if p != "__lh_var__"]
        if not real_parts:
            return None, "missing", []
        if len(real_parts) >= 3 or (not default_catalog and not default_database):
            return self.resolve(table_name)

        if len(real_parts) == 2:
            if default_catalog and "__lh_var__" not in parts:
                schema, status, cands = self.resolve(f"{default_catalog}.{'.'.join(real_parts)}")
                if status != "missing":
                    return schema, status, cands
                db_p, tbl_p = real_parts
                unscoped = [
                    s
                    for s in self.tables.values()
                    if not s.catalog_name
                    and s.database
                    and s.database.lower() == db_p
                    and s.name.lower() == tbl_p
                ]
                if len(unscoped) == 1:
                    return unscoped[0], "exact", [unscoped[0].full_name]
                if len(unscoped) > 1:
                    return None, "ambiguous", sorted(m.full_name for m in unscoped)
                return None, "missing", []
            return self.resolve(table_name)

        tbl_part = real_parts[0]
        if default_catalog and default_database:
            ctx_res = self.resolve(f"{default_catalog}.{default_database}.{tbl_part}")
            if ctx_res[1] != "missing":
                return ctx_res
            return None, "missing", []
        if default_database:
            ctx_res = self.resolve(f"{default_database}.{tbl_part}")
            if ctx_res[1] != "missing":
                return ctx_res
            return None, "missing", []

        if default_catalog:
            cat_low = default_catalog.lower()
            matches = [
                s
                for s in self.tables.values()
                if s.catalog_name
                and s.catalog_name.lower() == cat_low
                and s.name.lower() == tbl_part
            ]
            if len(matches) == 1:
                return matches[0], "exact", [matches[0].full_name]
            if len(matches) > 1:
                return None, "ambiguous", sorted(m.full_name for m in matches)
            return None, "missing", []

        return self.resolve(table_name)

    def get(self, table_name: str) -> TableSchema | None:
        schema, _, _ = self.resolve(table_name)
        return schema

    def all_tables(self) -> list[TableSchema]:
        return sorted(self.tables.values(), key=lambda t: (t.source_file, t.start_line, t.name))

    def to_dict(self) -> dict[str, Any]:
        return {
            "table_count": len(self.tables),
            "tables": [t.to_dict() for t in self.all_tables()],
            "schema_conflicts": list(self.schema_conflicts),
        }


@dataclass(slots=True)
class StatementAstIndex:
    """Single-pass AST index cached on `ParsedStatement` for audit rules."""

    cte_names: frozenset[str]
    selects: tuple[exp.Select, ...]
    tables: tuple[exp.Table, ...]
    likes: tuple[exp.Expression, ...]
    has_distinct_count: bool
    columns_by_select: dict[int, tuple[exp.Column, ...]]


_EMPTY_AST_INDEX = StatementAstIndex(
    cte_names=frozenset(),
    selects=(),
    tables=(),
    likes=(),
    has_distinct_count=False,
    columns_by_select={},
)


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
    used_template_preprocessing: bool = False
    used_syntax_normalization: bool = False
    sanitized_sql: str = ""
    default_catalog: str | None = None
    default_database: str | None = None
    dropped_template_branch_lines: tuple[int, ...] = ()
    is_branch_variant: bool = False
    _ast_index: StatementAstIndex | None = field(default=None, repr=False, compare=False)

    def get_ast_index(self) -> StatementAstIndex:
        """Build or return a cached single-pass AST index over `self.expression`."""
        cached = self._ast_index
        if cached is not None:
            return cached
        expr = self.expression
        if expr is None:
            self._ast_index = _EMPTY_AST_INDEX
            return _EMPTY_AST_INDEX

        cte_names: set[str] = set()
        selects: list[exp.Select] = []
        tables: list[exp.Table] = []
        likes: list[exp.Expression] = []
        has_distinct_count = False
        cols_by_sel: dict[int, list[exp.Column]] = {}

        CTE = exp.CTE
        Select = exp.Select
        Subquery = exp.Subquery
        Union = exp.Union
        Table = exp.Table
        Column = exp.Column
        Like = exp.Like
        ILike = exp.ILike
        Count = exp.Count
        Distinct = exp.Distinct
        Literal = exp.Literal
        Identifier = exp.Identifier
        DataType = exp.DataType
        Expr = exp.Expression

        stack: list[tuple[exp.Expression, int | None]] = [(expr, None)]
        while stack:
            node, cur_sel_id = stack.pop()
            cls = type(node)
            if cls is CTE:
                alias = node.alias_or_name
                if alias:
                    cte_names.add(alias.lower())
                child_sel_id: int | None = None
            elif cls is Select:
                selects.append(node)
                child_sel_id = id(node)
                cols_by_sel[child_sel_id] = []
            elif cls is Subquery or cls is Union:
                child_sel_id = None
            else:
                child_sel_id = cur_sel_id
                if cls is Table:
                    tables.append(node)
                elif cls is Column:
                    if cur_sel_id is not None:
                        cols_by_sel[cur_sel_id].append(node)
                    continue
                elif cls is Like or cls is ILike:
                    likes.append(node)
                elif cls is Count:
                    if type(node.this) is Distinct:
                        has_distinct_count = True
                elif cls is Literal or cls is Identifier or cls is DataType:
                    continue

            for v in node.args.values():
                tv = type(v)
                if tv is list:
                    for item in reversed(v):
                        if isinstance(item, Expr):
                            stack.append((item, child_sel_id))
                elif isinstance(v, Expr):
                    stack.append((v, child_sel_id))

        idx = StatementAstIndex(
            cte_names=frozenset(cte_names),
            selects=tuple(selects),
            tables=tuple(tables),
            likes=tuple(likes),
            has_distinct_count=has_distinct_count,
            columns_by_select={sid: tuple(cols) for sid, cols in cols_by_sel.items()},
        )
        self._ast_index = idx
        return idx


@dataclass(slots=True)
class AuditCoverage:
    """Completeness and trust metadata for a static SQL audit run."""

    files_scanned: int = 0
    statements_total: int = 0
    parsed_clean: int = 0
    parsed_normalized: int = 0
    templated_statements: int = 0
    parse_errors: int = 0
    catalog_tables: int = 0
    missing_tables: list[str] = field(default_factory=list)
    ambiguous_tables: list[str] = field(default_factory=list)
    suppressed_count: int = 0
    suppressed_by_rule: dict[str, int] = field(default_factory=dict)
    suppressed_findings: list[dict[str, Any]] = field(default_factory=list)
    suppressed_without_reason: int = 0
    indeterminate_checks: list[dict[str, Any]] = field(default_factory=list)
    baseline_filtered_count: int = 0
    online_explain: dict[str, Any] | None = None

    @property
    def complete(self) -> bool:
        return (
            self.parse_errors == 0
            and self.parsed_normalized == 0
            and not self.missing_tables
            and not self.ambiguous_tables
            and self.suppressed_count == 0
            and not self.indeterminate_checks
            and not (self.online_explain and self.online_explain["skipped"])
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "complete": self.complete,
            "files_scanned": self.files_scanned,
            "statements_total": self.statements_total,
            "parsed_clean": self.parsed_clean,
            "parsed_normalized": self.parsed_normalized,
            "templated_statements": self.templated_statements,
            "parse_errors": self.parse_errors,
            "catalog_tables": self.catalog_tables,
            "missing_tables": self.missing_tables,
            "ambiguous_tables": self.ambiguous_tables,
            "suppressed_count": self.suppressed_count,
            "suppressed_by_rule": self.suppressed_by_rule,
            "suppressed_findings": self.suppressed_findings,
            "suppressed_without_reason": self.suppressed_without_reason,
            "indeterminate_checks": self.indeterminate_checks,
            "baseline_filtered_count": self.baseline_filtered_count,
            **({"online_explain": self.online_explain} if self.online_explain is not None else {}),
        }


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
    baseline_context: tuple[str, ...] = field(default=(), repr=False, compare=False)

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
    warnings: list[dict[str, Any]] = field(default_factory=list)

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
            "warnings": self.warnings,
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


def _truncate_str(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


def _compact_json_len(obj: Any) -> int:
    import json

    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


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
    recognized_format: bool = False
    metric_lines_total: int = 0
    metric_lines_parsed: int = 0
    parse_warnings: list[str] = field(default_factory=list)

    def coverage_dict(self) -> dict[str, Any]:
        ratio = (
            round(self.metric_lines_parsed / self.metric_lines_total, 4)
            if self.metric_lines_total > 0
            else (1.0 if self.operators else 0.0)
        )
        return {
            "recognized_format": self.recognized_format,
            "operator_count": len(self.operators),
            "metric_lines_parsed": self.metric_lines_parsed,
            "metric_lines_total": self.metric_lines_total,
            "metric_coverage_ratio": ratio,
            "warnings": list(self.parse_warnings),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "engine": self.engine,
            "total_time_ms": round(self.total_time_ms, 2),
            "execution_time_ms": round(self.execution_time_ms, 2),
            "sql_statement": self.sql_statement,
            "operator_count": len(self.operators),
            "finding_count": len(self.findings),
            "coverage": self.coverage_dict(),
            "findings": [f.to_dict() for f in self.findings],
            "operators": [op.to_dict() for op in self.operators],
        }

    def to_ai_summary_dict(self, max_chars: int | None = None) -> dict[str, Any]:
        """Return a token-compressed structured summary tailored for LLM / AI Agents under a hard char budget."""
        budget = (
            max_chars
            if max_chars is not None
            else (
                min(3600, max(900, int(self.raw_char_count * 0.88)))
                if self.raw_char_count > 0
                else 3600
            )
        )
        top_ops = sorted(
            self.operators,
            key=lambda o: o.exec_time_ms.max_val or o.exec_time_ms.avg_val or 0.0,
            reverse=True,
        )[:5]

        def _compact_op(op: OperatorNode) -> dict[str, Any]:
            entry: dict[str, Any] = {
                "name": op.name,
                "id": op.operator_id,
                "fragment": op.fragment,
                "max_ms": op.exec_time_ms.max_val,
                "avg_ms": op.exec_time_ms.avg_val,
                "share_pct": round(op.time_share_pct, 2),
                "skew": round(op.time_skew_ratio, 2),
            }
            if op.row_skew_ratio > 1.0:
                entry["row_skew"] = round(op.row_skew_ratio, 2)
            if op.distribution:
                entry["dist"] = op.distribution
            if op.table_name:
                entry["table"] = op.table_name
            if op.peak_mem_bytes.max_val is not None:
                entry["peak_mem"] = op.peak_mem_bytes.max_val
            if op.scan_selectivity is not None:
                entry["sel"] = round(op.scan_selectivity, 4)
            return entry

        findings_by_rule: dict[str, int] = {}
        for f in self.findings:
            findings_by_rule[f.rule_id] = findings_by_rule.get(f.rule_id, 0) + 1

        compact_findings = [
            {
                "rule_id": f.rule_id,
                "severity": f.severity.value,
                "operator": f.operator,
                "fragment": f.fragment,
                "message": _truncate_str(f.message, 80),
                "suggestion": _truncate_str(f.suggestion, 80),
            }
            for f in self.findings
        ]

        payload: dict[str, Any] = {
            "query_id": self.query_id,
            "engine": self.engine,
            "total_time_ms": round(self.total_time_ms, 2),
            "execution_time_ms": round(self.execution_time_ms, 2),
            "sql_statement": _truncate_str(self.sql_statement, 140),
            "coverage": {
                "recognized": self.recognized_format,
                "operators": len(self.operators),
                "metric_ratio": self.coverage_dict()["metric_coverage_ratio"],
                "warnings": list(self.parse_warnings),
            },
            "total_findings": len(self.findings),
            "findings_by_rule": findings_by_rule,
            "findings": compact_findings,
            "top_bottleneck_operators": [_compact_op(op) for op in top_ops],
        }

        truncated = len(self.sql_statement) > 140

        def _measure_with_stats(data: dict[str, Any], is_trunc: bool) -> int:
            data["compression_stats"] = {
                "raw_chars": self.raw_char_count,
                "summary_chars": 0,
                "output_budget_chars": budget,
                "truncated": is_trunc,
                "compression_ratio": 0.0,
            }
            return _compact_json_len(data)

        if budget > 0 and _measure_with_stats(payload, truncated) > budget:
            truncated = True
            for item in payload["findings"]:
                item.pop("suggestion", None)
                item["message"] = _truncate_str(item.get("message", ""), 50)
            payload["sql_statement"] = _truncate_str(self.sql_statement, 64)

        if budget > 0 and _measure_with_stats(payload, truncated) > budget:
            for item in payload["findings"]:
                item.pop("message", None)
            payload["sql_statement"] = ""

        if budget > 0 and _measure_with_stats(payload, truncated) > budget:
            while payload["findings"] and _measure_with_stats(payload, True) > budget:
                payload["findings"].pop()

        if budget > 0 and _measure_with_stats(payload, truncated) > budget:
            while (
                len(payload["top_bottleneck_operators"]) > 1
                and _measure_with_stats(payload, True) > budget
            ):
                payload["top_bottleneck_operators"].pop()

        # Finalize exact summary_chars & compression_ratio
        _measure_with_stats(payload, truncated)
        compact_len = _compact_json_len(payload)
        payload["compression_stats"]["summary_chars"] = compact_len
        payload["compression_stats"]["compression_ratio"] = (
            round(1.0 - (compact_len / self.raw_char_count), 4) if self.raw_char_count > 0 else 0.0
        )
        return payload


@dataclass(slots=True)
class OperatorDiff:
    """Execution metric comparison for a matched operator between two profiles."""

    key: str
    name: str
    operator_id: str
    fragment: str
    table_name: str = ""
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
            "table_name": self.table_name,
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
    delta_total_ms: float | None = 0.0
    speedup_ratio: float | None = None
    comparable: bool = True
    comparability_warnings: list[str] = field(default_factory=list)
    before_coverage: dict[str, Any] = field(default_factory=dict)
    after_coverage: dict[str, Any] = field(default_factory=dict)
    resolved_findings: list[ProfileFinding] = field(default_factory=list)
    new_findings: list[ProfileFinding] = field(default_factory=list)
    persisting_findings: list[ProfileFinding] = field(default_factory=list)
    operator_diffs: list[OperatorDiff] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "before_query_id": self.before_query_id,
            "after_query_id": self.after_query_id,
            "engine": self.engine,
            "comparable": self.comparable,
            "comparability_warnings": self.comparability_warnings,
            "before_coverage": self.before_coverage,
            "after_coverage": self.after_coverage,
            "before_total_ms": round(self.before_total_ms, 2),
            "after_total_ms": round(self.after_total_ms, 2),
            "delta_total_ms": round(self.delta_total_ms, 2)
            if self.delta_total_ms is not None
            else None,
            "speedup_ratio": round(self.speedup_ratio, 2)
            if self.speedup_ratio is not None
            else None,
            "resolved_findings": [f.to_dict() for f in self.resolved_findings],
            "new_findings": [f.to_dict() for f in self.new_findings],
            "persisting_findings": [f.to_dict() for f in self.persisting_findings],
            "operator_diffs": [d.to_dict() for d in self.operator_diffs],
        }

    def to_ai_summary_dict(self, max_chars: int = 4000) -> dict[str, Any]:
        """Return a token-compressed before/after diff summary under a hard char budget."""

        def _compact_finding(f: ProfileFinding) -> dict[str, Any]:
            return {
                "rule_id": f.rule_id,
                "severity": f.severity.value,
                "operator": f.operator,
                "fragment": f.fragment,
            }

        top_diffs = sorted(
            self.operator_diffs,
            key=lambda d: (
                abs(d.delta_ms) if d.delta_ms is not None else (d.after_ms or d.before_ms or 0.0)
            ),
            reverse=True,
        )[:8]

        def _compact_op_diff(d: OperatorDiff) -> dict[str, Any]:
            item: dict[str, Any] = {
                "key": d.key,
                "status": d.status,
                "before_ms": round(d.before_ms, 2) if d.before_ms is not None else None,
                "after_ms": round(d.after_ms, 2) if d.after_ms is not None else None,
                "delta_ms": round(d.delta_ms, 2) if d.delta_ms is not None else None,
            }
            if d.delta_pct is not None:
                item["delta_pct"] = round(d.delta_pct, 2)
            if d.table_name:
                item["table"] = d.table_name
            return item

        payload: dict[str, Any] = {
            "comparable": self.comparable,
            "comparability_warnings": list(self.comparability_warnings),
            "before_query_id": self.before_query_id,
            "after_query_id": self.after_query_id,
            "engine": self.engine,
            "before_total_ms": round(self.before_total_ms, 2),
            "after_total_ms": round(self.after_total_ms, 2),
            "delta_total_ms": round(self.delta_total_ms, 2)
            if self.delta_total_ms is not None
            else None,
            "speedup_ratio": round(self.speedup_ratio, 2)
            if self.speedup_ratio is not None
            else None,
            "findings_summary": {
                "resolved": len(self.resolved_findings),
                "new": len(self.new_findings),
                "persisting": len(self.persisting_findings),
            },
            "resolved_findings": [_compact_finding(f) for f in self.resolved_findings],
            "new_findings": [_compact_finding(f) for f in self.new_findings],
            "persisting_findings": [_compact_finding(f) for f in self.persisting_findings],
            "total_operator_diffs": len(self.operator_diffs),
            "operator_diffs": [_compact_op_diff(d) for d in top_diffs],
            "output_budget_chars": max_chars,
            "truncated": len(self.operator_diffs) > len(top_diffs),
        }

        if max_chars > 0 and _compact_json_len(payload) > max_chars:
            payload["truncated"] = True
            while (
                payload["persisting_findings"]
                or payload["new_findings"]
                or payload["resolved_findings"]
            ) and _compact_json_len(payload) > max_chars:
                if payload["persisting_findings"]:
                    payload["persisting_findings"].pop()
                elif payload["resolved_findings"]:
                    payload["resolved_findings"].pop()
                elif payload["new_findings"]:
                    payload["new_findings"].pop()
            while payload["operator_diffs"] and _compact_json_len(payload) > max_chars:
                payload["operator_diffs"].pop()
            if _compact_json_len(payload) > max_chars and payload["comparability_warnings"]:
                payload["comparability_warnings"] = [
                    _truncate_str(w, 60) for w in payload["comparability_warnings"]
                ]

        return payload


@dataclass(slots=True)
class DqcCheck:
    """Generated Data Quality Check (DQC) SQL assertion."""

    check_id: str
    table: str
    layer: str
    category: str  # freshness | uniqueness | null_rate | non_negative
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
