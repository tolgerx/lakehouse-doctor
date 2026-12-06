"""Core domain models for lakehouse-doctor."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, fields, replace
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlglot import exp


class Severity(str, Enum):
    """Severity level for SQL audit diagnostics."""

    CRITICAL = "CRITICAL"
    WARNING = "WARNING"
    INFO = "INFO"


SEVERITY_ORDER: dict[Severity, int] = {
    Severity.CRITICAL: 0, Severity.WARNING: 1, Severity.INFO: 2,
}


def normalize_type_family(raw_type: str) -> str:
    """Map a SQL data type string into a canonical type family for comparison."""
    cleaned = raw_type.strip().upper()
    base = cleaned.split("(")[0].split("<")[0].strip().removesuffix(" UNSIGNED")

    if base in {
        "STRING", "VARCHAR", "CHAR", "TEXT", "NVARCHAR", "NCHAR", "CLOB",
    }:
        return "STRING"
    if base in {
        "TINYINT", "SMALLINT", "INT", "INTEGER", "BIGINT", "LARGEINT", "INT2", "INT4", "INT8",
        "SHORT", "LONG", "BYTEINT", "UNSIGNED",
    }:
        return "INT"
    if base in {"DECIMAL", "DECIMALV2", "DECIMALV3", "NUMERIC", "DEC", "NUMBER"}:
        return "DECIMAL"
    if base in {"FLOAT", "DOUBLE", "DOUBLE PRECISION", "REAL", "FLOAT4", "FLOAT8"}:
        return "FLOAT"
    if base in {"DATE", "DATEV2"}:
        return "DATE"
    if base in {
        "DATETIME", "DATETIMEV2", "TIMESTAMP", "TIMESTAMP_LTZ", "TIMESTAMP_NTZ", "TIMESTAMP_TZ",
        "TIMESTAMPTZ",
    }:
        return "TIMESTAMP"
    if base in {"BOOLEAN", "BOOL"}:
        return "BOOLEAN"
    if base in {
        "ARRAY", "MAP", "STRUCT", "ROW", "MULTISET", "JSON", "JSONB", "VARIANT", "HLL", "BITMAP",
    }:
        return "COMPLEX"
    return "UNKNOWN"


def format_table_ref(tbl: exp.Table) -> str:
    """Format an `exp.Table` preserving catalog, db, and table segments when present."""
    parts = [p for p in (tbl.catalog, tbl.db, tbl.name) if p]
    return ".".join(parts)


def infer_layer(table_name: str) -> str:
    """Infer warehouse layer (ODS/DWD/DIM/DWS/ADS/OTHER) from database prefix or table name."""
    layers = (
        ("ods", "ODS"), ("dwd", "DWD"), ("dim", "DIM"), ("dws", "DWS"), ("ads", "ADS"),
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


def _dataclass_fields(obj: Any, *exclude: str) -> dict[str, Any]:
    """Serialize plain fields while leaving nested/custom representations to the caller."""
    return {f.name: getattr(obj, f.name) for f in fields(obj) if f.name not in exclude}


def _round_opt(value: float | None, ndigits: int) -> float | None:
    return round(value, ndigits) if value is not None else None


class _VersionedDict(dict):
    """Track in-place mutations to lookup data exposed as a public dictionary."""

    version = 0

    def __setitem__(self, key: Any, value: Any) -> None:
        super().__setitem__(key, value)
        self.version += 1

    def __delitem__(self, key: Any) -> None:
        super().__delitem__(key)
        self.version += 1

    def clear(self) -> None:
        super().clear()
        self.version += 1

    def pop(self, key: Any, *default: Any) -> Any:
        result = super().pop(key, *default)
        self.version += 1
        return result

    def popitem(self) -> tuple[Any, Any]:
        result = super().popitem()
        self.version += 1
        return result

    def setdefault(self, key: Any, default: Any = None) -> Any:
        if key not in self:
            self[key] = default
        return self[key]

    def update(self, *args: Any, **kwargs: Any) -> None:
        self.version += 1
        super().update(*args, **kwargs)

    def __ior__(self, other: Any) -> _VersionedDict:
        self.update(other)
        return self


@dataclass(slots=True)
class ColumnInfo:
    """Metadata for a single table column extracted from DDL."""

    name: str
    data_type: str
    normalized_type: str
    comment: str | None = None
    nullable: bool = True

    def to_dict(self) -> dict[str, Any]:
        return _dataclass_fields(self)


@dataclass(slots=True)
class TableSchema:
    """Offline schema definition for a warehouse/lakehouse table."""

    name: str
    database: str | None = None
    engine: str = "generic"  # doris | starrocks | paimon | flink | generic
    table_model: str = "UNKNOWN"  # DUPLICATE | UNIQUE | AGGREGATE | PRIMARY | VIEW | VIRTUAL | UNKNOWN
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

    _col_version: int = field(default=-1, init=False, repr=False, compare=False)
    _partition_cache: tuple[tuple[str, ...], frozenset[str]] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "columns":
            if not isinstance(value, _VersionedDict):
                value = _VersionedDict(value)
            object.__setattr__(self, "_col_index", None)
        object.__setattr__(self, name, value)

    def __getstate__(self) -> tuple[None, dict[str, Any]]:
        # The on-disk parser cache accepts only the original schema data types.
        state = _dataclass_fields(self, "_col_version", "_partition_cache", "_col_index")
        state["columns"] = dict(self.columns)
        return None, state

    def __setstate__(self, state: tuple[None, dict[str, Any]]) -> None:
        for name, value in state[1].items():
            if name != "_col_index":
                setattr(self, name, value)
        self._col_version = -1
        self._partition_cache = None

    @property
    def full_name(self) -> str:
        return ".".join(p for p in (self.catalog_name, self.database, self.name) if p)

    @property
    def layer(self) -> str:
        return infer_layer(self.full_name)

    def _refresh_column_index(self) -> None:
        version = self.columns.version
        if self._col_index is None or version != self._col_version:
            self._col_index = {key.lower(): value for key, value in self.columns.items()}
            self._col_version = version
            self._partition_cache = None

    def get_column(self, col_name: str) -> ColumnInfo | None:
        self._refresh_column_index()
        return self._col_index.get(col_name.strip('`" ').lower())

    @property
    def partition_set(self) -> frozenset[str]:
        self._refresh_column_index()
        names = tuple(self.partition_columns)
        if self._partition_cache is None or self._partition_cache[0] != names:
            self._partition_cache = (names, frozenset(name.lower() for name in names))
        return self._partition_cache[1]

    def clone(self) -> TableSchema:
        """Return an independent copy so ALTER TABLE mutations never leak across caches."""
        return replace(
            self, columns={key: replace(col) for key, col in self.columns.items()},
            key_columns=list(self.key_columns), partition_columns=list(self.partition_columns),
            bucket_columns=list(self.bucket_columns), properties=dict(self.properties),
            _col_index=None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "catalog_name": self.catalog_name, "database": self.database,
            "full_name": self.full_name, "layer": self.layer, "engine": self.engine,
            "table_model": self.table_model,
            "columns": [c.to_dict() for c in self.columns.values()],
            "key_columns": self.key_columns, "partition_columns": self.partition_columns,
            "bucket_columns": self.bucket_columns, "bucket_count": self.bucket_count,
            "properties": self.properties, "comment": self.comment, "source_file": self.source_file,
            "start_line": self.start_line,
        }


@dataclass(slots=True)
class Catalog:
    """In-memory offline metadata catalog built from project DDL files."""

    tables: dict[str, TableSchema] = field(default_factory=dict)
    schema_conflicts: list[dict[str, Any]] = field(default_factory=list)

    _by_name: dict[str, list[TableSchema]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _by_db_name: dict[tuple[str, str], list[TableSchema]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _by_cat_name: dict[tuple[str, str], list[TableSchema]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _index_version: int = field(default=-1, init=False, repr=False, compare=False)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "tables":
            if not isinstance(value, _VersionedDict):
                value = _VersionedDict(value)
            object.__setattr__(self, "_index_version", -1)
        object.__setattr__(self, name, value)

    def add(self, schema: TableSchema) -> None:
        key = schema.full_name.lower()
        append_to_index = self._index_version == self.tables.version and key not in self.tables
        self.tables[key] = schema
        if append_to_index:
            self._index_schema(schema)
            self._index_version = self.tables.version

    def _index_schema(self, schema: TableSchema) -> None:
        name = schema.name.lower()
        self._by_name.setdefault(name, []).append(schema)
        if schema.database:
            self._by_db_name.setdefault((schema.database.lower(), name), []).append(schema)
        if schema.catalog_name:
            self._by_cat_name.setdefault((schema.catalog_name.lower(), name), []).append(schema)

    def _refresh_indexes(self) -> None:
        if self._index_version == self.tables.version:
            return
        self._by_name.clear()
        self._by_db_name.clear()
        self._by_cat_name.clear()
        for schema in self.tables.values():
            self._index_schema(schema)
        self._index_version = self.tables.version

    @staticmethod
    def _classify_matches(matches: list[TableSchema]) -> tuple[TableSchema | None, str, list[str]]:
        if len(matches) == 1:
            return matches[0], "exact", [matches[0].full_name]
        if matches:
            return None, "ambiguous", sorted(match.full_name for match in matches)
        return None, "missing", []

    @staticmethod
    def _name_parts(name: str) -> list[str]:
        return [part for raw in name.split(".") if (part := raw.strip("`\"' ").lower())]

    def resolve(self, table_name: str) -> tuple[TableSchema | None, str, list[str]]:
        """Return (schema, status, candidates) without crossing explicit namespaces."""
        parts = self._name_parts(table_name)
        if schema := self.tables.get(".".join(parts)):
            return schema, "exact", [schema.full_name]
        if not parts or len(parts) > 3 or parts[-1] == "__lh_var__":
            return None, "missing", []
        placeholder = "__lh_var__"
        if len(parts) == 3 and placeholder not in parts:
            return None, "missing", []
        name = parts[-1]
        self._refresh_indexes()
        by_name = self._by_name.get(name, [])
        if len(parts) == 1 or all(part == placeholder for part in parts[:-1]):
            return self._classify_matches(by_name)
        if len(parts) == 3 and parts[0] != placeholder:
            return self._classify_matches(self._by_cat_name.get((parts[0], name), []))
        matches = self._by_db_name.get((parts[-2], name), [])
        if (
            len(parts) == 2
            and not matches
            and not any(s.database or s.catalog_name for s in by_name)
        ):
            matches = by_name
        return self._classify_matches(matches)

    def resolve_in_context(
        self, table_name: str, default_catalog: str | None = None,
        default_database: str | None = None,
    ) -> tuple[TableSchema | None, str, list[str]]:
        """Resolve a name with active USE / USE CATALOG session defaults."""
        parts = self._name_parts(table_name)
        if not parts or len(parts) >= 3 or "__lh_var__" in parts:
            return self.resolve(table_name)
        name = parts[-1]
        database = parts[0] if len(parts) == 2 else default_database
        if not default_catalog:
            return self.resolve(f"{database}.{name}" if database else table_name)
        if database:
            result = self.resolve(f"{default_catalog}.{database}.{name}")
            if result[1] != "missing":
                return result
            schema = self.tables.get(f"{database.lower()}.{name}")
            if schema is not None and not schema.catalog_name:
                return self._classify_matches([schema])
            if len(parts) == 1:
                self._refresh_indexes()
                candidates = self._by_name.get(name, [])
                if not any(s.database or s.catalog_name for s in candidates):
                    return self._classify_matches(candidates)
            return None, "missing", []
        self._refresh_indexes()
        return self._classify_matches(self._by_cat_name.get((default_catalog.lower(), name), []))

    def get(self, table_name: str) -> TableSchema | None:
        schema, _, _ = self.resolve(table_name)
        return schema

    def all_tables(self) -> list[TableSchema]:
        return sorted(self.tables.values(), key=lambda t: (t.source_file, t.start_line, t.name))

    def to_dict(self) -> dict[str, Any]:
        return {
            "table_count": len(self.tables), "tables": [t.to_dict() for t in self.all_tables()],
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
    distinct_counts_by_select: dict[int, int] = field(default_factory=dict)


_EMPTY_AST_INDEX = StatementAstIndex(
    cte_names=frozenset(), selects=(), tables=(), likes=(), has_distinct_count=False,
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
    _is_create_tbl_cache: bool | None = field(default=None, init=False, repr=False, compare=False)

    _line_cache: tuple[str, tuple[str, ...]] | None = field(
        default=None, init=False, repr=False, compare=False
    )
    _lower_lines: tuple[str, ...] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    _select_scope_cache: Any = field(default=None, init=False, repr=False, compare=False)

    def __getstate__(self) -> tuple[None, dict[str, Any]]:
        return None, _dataclass_fields(
            self, "_ast_index", "_select_scope_cache", "_line_cache", "_lower_lines"
        )

    def __setstate__(self, state: tuple[None, dict[str, Any]]) -> None:
        for name, value in state[1].items():
            setattr(self, name, value)
        self._ast_index = None
        self._select_scope_cache = None
        self._line_cache = None
        self._lower_lines = None
        if not hasattr(self, "_is_create_tbl_cache"):
            self._is_create_tbl_cache = None

    def get_lines(self) -> tuple[str, ...]:
        cached = getattr(self, "_line_cache", None)
        if cached is None or self.sql != cached[0]:
            cached = self._line_cache = (self.sql, tuple(self.sql.splitlines()))
            self._lower_lines = None
        return cached[1]

    def get_lower_lines(self) -> tuple[str, ...]:
        lines = self.get_lines()
        if self._lower_lines is None:
            self._lower_lines = tuple(line.lower() for line in lines)
        return self._lower_lines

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
        from sqlglot import exp

        selects: list[exp.Select] = []
        tables: list[exp.Table] = []
        likes: list[exp.Expression] = []
        has_distinct_count = False
        cols_by_sel: dict[int, list[exp.Column]] = {}

        CTE = exp.CTE
        Select = exp.Select
        Subquery = exp.Subquery
        Query = exp.Query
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

        distinct_counts: dict[int, int] = {}
        stack: list[tuple[exp.Expression, int | None, bool]] = [(expr, None, False)]
        while stack:
            node, cur_sel_id, projection = stack.pop()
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
            elif cls is Subquery or isinstance(node, Query):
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
                        if projection and cur_sel_id is not None:
                            distinct_counts[cur_sel_id] = distinct_counts.get(cur_sel_id, 0) + 1
                elif cls is Literal or cls is Identifier or cls is DataType:
                    continue

            for arg, v in node.args.items():
                in_projection = (
                    arg == "expressions"
                    if cls is Select
                    else (projection and child_sel_id is not None)
                )
                tv = type(v)
                if tv is list:
                    for item in reversed(v):
                        if isinstance(item, Expr):
                            stack.append((item, child_sel_id, in_projection))
                elif isinstance(v, Expr):
                    stack.append((v, child_sel_id, in_projection))

        idx = StatementAstIndex(
            cte_names=frozenset(cte_names), selects=tuple(selects), tables=tuple(tables),
            likes=tuple(likes), has_distinct_count=has_distinct_count,
            columns_by_select={sid: tuple(cols) for sid, cols in cols_by_sel.items()},
            distinct_counts_by_select=distinct_counts,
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
            and not (self.online_explain and self.online_explain.get("skipped"))
        )

    def to_dict(self) -> dict[str, Any]:
        result = {"complete": self.complete, **_dataclass_fields(self, "online_explain")}
        if self.online_explain is not None:
            result["online_explain"] = self.online_explain
        return result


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
        values = _dataclass_fields(self, "baseline_context")
        values["severity"] = self.severity.value
        return values


@dataclass(frozen=True, slots=True)
class TableEdge:
    """Directed table-level lineage edge."""

    source: str
    target: str
    file_path: str

    def to_dict(self) -> dict[str, str]:
        return _dataclass_fields(self)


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
        return _dataclass_fields(self)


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
        view_set = {name.lower() for name in self.views}
        nodes = []
        for tbl in self.tables:
            schema = self.catalog.get(tbl)
            nodes.append(
                {
                    "id": tbl, "layer": infer_layer(tbl), "is_view": tbl.lower() in view_set,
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
            "nodes": nodes, "table_edges": [e.to_dict() for e in self.table_edges],
            "column_edges": [e.to_dict() for e in self.column_edges], "warnings": self.warnings,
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
        return _dataclass_fields(self)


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
            "root": self.root, "column": self.column, "direction": self.direction,
            "total_affected": len(self.affected), "by_layer": by_layer,
            "affected": [a.to_dict() for a in self.affected],
        }


@dataclass(slots=True)
class MetricStats:
    """Aggregated operator metric statistics across fragment/pipeline instances."""

    sum_val: float | None = None
    avg_val: float | None = None
    max_val: float | None = None
    min_val: float | None = None

    def peak(self) -> float | None:
        return next(
            (value for value in (self.max_val, self.avg_val, self.sum_val) if value is not None),
            None,
        )

    def total(self) -> float | None:
        if self.sum_val is not None:
            return self.sum_val
        return self.avg_val if self.avg_val is not None else self.max_val

    def to_dict(self) -> dict[str, float | None]:
        return {
            "sum": self.sum_val, "avg": self.avg_val, "max": self.max_val, "min": self.min_val,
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
        values = _dataclass_fields(
            self, "build_rows", "probe_rows", "input_rows", "tablets_num", "spill_time_ms",
            "raw_metrics",
        )
        for name, value in values.items():
            if isinstance(value, MetricStats):
                values[name] = value.to_dict()
        values.update(
            time_share_pct=round(self.time_share_pct, 2),
            time_skew_ratio=round(self.time_skew_ratio, 2),
            row_skew_ratio=round(self.row_skew_ratio, 2),
            scan_selectivity=_round_opt(self.scan_selectivity, 4),
        )
        return values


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
        return {**_dataclass_fields(self), "severity": self.severity.value}


def _truncate_str(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


def _compact_json_len(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _trim_summary_list(items: list[Any], size: int, budget: int, minimum: int = 0) -> int:
    while size > budget and len(items) > minimum:
        removed = items.pop()
        size -= _compact_json_len(removed) + bool(items)
    return size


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
            "recognized_format": self.recognized_format, "operator_count": len(self.operators),
            "metric_lines_parsed": self.metric_lines_parsed,
            "metric_lines_total": self.metric_lines_total, "metric_coverage_ratio": ratio,
            "warnings": list(self.parse_warnings),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id, "engine": self.engine,
            "total_time_ms": round(self.total_time_ms, 2),
            "execution_time_ms": round(self.execution_time_ms, 2),
            "sql_statement": self.sql_statement, "operator_count": len(self.operators),
            "finding_count": len(self.findings), "coverage": self.coverage_dict(),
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
            self.operators, key=lambda o: o.exec_time_ms.max_val or o.exec_time_ms.avg_val or 0.0,
            reverse=True,
        )[:5]

        def _compact_op(op: OperatorNode) -> dict[str, Any]:
            entry: dict[str, Any] = {
                "name": op.name, "id": op.operator_id, "fragment": op.fragment,
                "max_ms": op.exec_time_ms.max_val, "avg_ms": op.exec_time_ms.avg_val,
                "share_pct": round(op.time_share_pct, 2), "skew": round(op.time_skew_ratio, 2),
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
                "rule_id": f.rule_id, "severity": f.severity.value, "operator": f.operator,
                "fragment": f.fragment, "message": _truncate_str(f.message, 80),
                "suggestion": _truncate_str(f.suggestion, 80),
            }
            for f in self.findings
        ]

        payload: dict[str, Any] = {
            "query_id": self.query_id, "engine": self.engine,
            "total_time_ms": round(self.total_time_ms, 2),
            "execution_time_ms": round(self.execution_time_ms, 2),
            "sql_statement": _truncate_str(self.sql_statement, 140),
            "coverage": {
                "recognized": self.recognized_format, "operators": len(self.operators),
                "metric_ratio": self.coverage_dict()["metric_coverage_ratio"],
                "warnings": list(self.parse_warnings),
            },
            "total_findings": len(self.findings), "findings_by_rule": findings_by_rule,
            "findings": compact_findings,
            "top_bottleneck_operators": [_compact_op(op) for op in top_ops],
        }

        stats = payload["compression_stats"] = {
            "raw_chars": self.raw_char_count, "summary_chars": 0, "output_budget_chars": budget,
            "truncated": (
                len(self.sql_statement) > 140
                or len(self.operators) > len(top_ops)
                or any(len(f.message) > 80 or len(f.suggestion) > 80 for f in self.findings)
            ),
            "compression_ratio": 0.0,
        }

        def measure() -> int:
            # Iterate only over the size of the two variable-width numeric fields.
            base = _compact_json_len(payload)
            base -= _compact_json_len(stats["summary_chars"])
            base -= _compact_json_len(stats["compression_ratio"])
            ratio = stats["compression_ratio"]
            tried: set[int] = set()
            size = base + len(str(ratio))
            while size not in tried:
                tried.add(size)
                ratio = round(1.0 - size / self.raw_char_count, 4) if self.raw_char_count else 0.0
                actual = base + len(str(size)) + len(str(ratio))
                if actual == size:
                    break
                size = actual
            # Rounding can alternate between two lengths. Stabilize the count
            # with the last rounded ratio in that case.
            while (actual := base + len(str(size)) + len(str(ratio))) != size:
                size = actual
            stats.update(summary_chars=size, compression_ratio=ratio)
            return size

        if budget > 0 and measure() > budget:
            stats["truncated"] = True
            for item in compact_findings:
                item.pop("suggestion")
                item["message"] = _truncate_str(item["message"], 50)
            payload["sql_statement"] = _truncate_str(self.sql_statement, 64)

        if budget > 0 and measure() > budget:
            for item in compact_findings:
                item.pop("message")
            payload["sql_statement"] = ""
            size = _trim_summary_list(compact_findings, measure(), budget)
            _trim_summary_list(payload["top_bottleneck_operators"], size, budget, minimum=1)
        measure()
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
        values = _dataclass_fields(self)
        for name in ("before_ms", "after_ms", "delta_ms", "delta_pct", "before_skew", "after_skew"):
            values[name] = _round_opt(values[name], 2)
        return values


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
            "before_query_id": self.before_query_id, "after_query_id": self.after_query_id,
            "engine": self.engine, "comparable": self.comparable,
            "comparability_warnings": self.comparability_warnings,
            "before_coverage": self.before_coverage, "after_coverage": self.after_coverage,
            "before_total_ms": round(self.before_total_ms, 2),
            "after_total_ms": round(self.after_total_ms, 2),
            "delta_total_ms": _round_opt(self.delta_total_ms, 2),
            "speedup_ratio": _round_opt(self.speedup_ratio, 2),
            "resolved_findings": [f.to_dict() for f in self.resolved_findings],
            "new_findings": [f.to_dict() for f in self.new_findings],
            "persisting_findings": [f.to_dict() for f in self.persisting_findings],
            "operator_diffs": [d.to_dict() for d in self.operator_diffs],
        }

    def to_ai_summary_dict(self, max_chars: int = 4000) -> dict[str, Any]:
        """Return a token-compressed before/after diff summary under a hard char budget."""

        def _compact_finding(f: ProfileFinding) -> dict[str, Any]:
            return {
                "rule_id": f.rule_id, "severity": f.severity.value, "operator": f.operator,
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
                "key": d.key, "status": d.status, "before_ms": _round_opt(d.before_ms, 2),
                "after_ms": _round_opt(d.after_ms, 2), "delta_ms": _round_opt(d.delta_ms, 2),
            }
            if d.delta_pct is not None:
                item["delta_pct"] = round(d.delta_pct, 2)
            if d.table_name:
                item["table"] = d.table_name
            return item

        payload: dict[str, Any] = {
            "comparable": self.comparable,
            "comparability_warnings": list(self.comparability_warnings),
            "before_query_id": self.before_query_id, "after_query_id": self.after_query_id,
            "engine": self.engine, "before_total_ms": round(self.before_total_ms, 2),
            "after_total_ms": round(self.after_total_ms, 2),
            "delta_total_ms": _round_opt(self.delta_total_ms, 2),
            "speedup_ratio": _round_opt(self.speedup_ratio, 2),
            "findings_summary": {
                "resolved": len(self.resolved_findings), "new": len(self.new_findings),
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
            size = _compact_json_len(payload)
            for key in (
                "persisting_findings", "resolved_findings", "new_findings", "operator_diffs",
            ):
                size = _trim_summary_list(payload[key], size, max_chars)
            if size > max_chars:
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
        return {**_dataclass_fields(self), "severity": self.severity.value}


@dataclass(slots=True)
class DqcSuite:
    """Collection of generated DQC assertion queries."""

    checks: list[DqcCheck] = field(default_factory=list)
    date_var: str = "${biz_date}"

    def to_sql(self) -> str:
        lines = [
            "-- Generated by lakehouse-doctor (lh-doctor dqc)",
            f"-- Partition date variable: {self.date_var}", f"-- Total checks: {len(self.checks)}",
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
            "date_var": self.date_var, "total_checks": len(self.checks), "by_category": by_category,
            "checks": [c.to_dict() for c in self.checks],
        }
