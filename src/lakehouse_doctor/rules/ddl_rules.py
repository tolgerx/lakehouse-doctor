"""DDL modeling and configuration audit rules (LH101 - LH106)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ..catalog import parse_table_ddl
from ..config import DEFAULT_LAYERED_PREFIXES
from ..models import Catalog, Diagnostic, ParsedStatement, Severity, TableSchema
from .base import AuditRule, RuleSpec, find_line_in_statement, make_diagnostic

if TYPE_CHECKING:
    from ..config import DoctorConfig

_WITH_PROPERTIES_RE = re.compile(r"\bWITH\s*\(", re.IGNORECASE)
_LAYERED = {"ODS", "DWD", "DWS", "ADS"}
_STREAMING_CONNECTORS = {"kafka", "datagen", "filesystem", "print", "blackhole"}
_LOW_CARD_OR_DATE_COLS = {
    "dt",
    "ds",
    "pt",
    "p_date",
    "stat_date",
    "biz_date",
    "etl_date",
    "status",
    "order_status",
    "is_deleted",
    "deleted",
    "gender",
}


def _table_model_schema(stmt: ParsedStatement) -> TableSchema | None:
    schema = parse_table_ddl(stmt)
    return schema if schema is not None and schema.table_model != "VIEW" else None


class DorisUniqueMowRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH101",
        severity=Severity.WARNING,
        title="Unique Key missing Merge-on-Write",
        description="Doris Unique Key tables perform best on queries when Merge-on-Write is enabled.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        schema = _table_model_schema(stmt)
        if not schema or schema.engine != "doris":
            return []
        if schema.table_model != "UNIQUE":
            return []

        mow = {k.lower(): v for k, v in schema.properties.items()}.get(
            "enable_unique_key_merge_on_write", ""
        ).lower()
        if mow == "true":
            return []

        line = find_line_in_statement(stmt, "UNIQUE KEY")
        return [
            make_diagnostic(
                self.spec,
                stmt,
                line,
                f'Table `{schema.name}` uses UNIQUE KEY without `enable_unique_key_merge_on_write = "true"`.',
                'Add `"enable_unique_key_merge_on_write" = "true"` inside PROPERTIES for fast point/range reads.',
            )
        ]


class DorisBucketSizingRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH102",
        severity=Severity.WARNING,
        title="Suboptimal bucket count",
        description="Excessive buckets (>64) cause tablet metadata explosion; single bucket on fact tables limits parallelism.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        schema = _table_model_schema(stmt)
        if not schema or schema.engine not in {"doris", "starrocks"}:
            return []
        if not isinstance(schema.bucket_count, int):
            return []

        max_buckets = config.audit.max_buckets if config is not None else 64
        line = find_line_in_statement(stmt, "BUCKETS")
        if schema.bucket_count > max_buckets:
            return [
                make_diagnostic(
                    self.spec,
                    stmt,
                    line,
                    f"Table `{schema.name}` specifies `BUCKETS {schema.bucket_count}` (exceeds limit {max_buckets}), risking tablet proliferation and BE overhead.",
                    "Target 100MB-1GB per tablet, or use `BUCKETS AUTO` in Doris 2.x+.",
                )
            ]
        if schema.bucket_count == 1 and schema.layer != "DIM":
            return [
                make_diagnostic(
                    self.spec,
                    stmt,
                    line,
                    f"Non-dimension table `{schema.name}` specifies `BUCKETS 1`, which bottlenecks scan/load parallelism.",
                    "Use at least 4-16 buckets for fact/summary tables or `BUCKETS AUTO`.",
                )
            ]
        return []


class MissingPartitionRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH103",
        severity=Severity.WARNING,
        title="Layered table missing partition definition",
        description="Warehouse fact/summary tables (ods_/dwd_/dws_/ads_) should define partitioning to prevent full-table scans.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        schema = _table_model_schema(stmt)
        if not schema or not schema.columns:
            # CTAS / CREATE TABLE LIKE inherit the source schema and partitioning; nothing to judge here
            return []
        prefixes = config.audit.layered_prefixes if config is not None else DEFAULT_LAYERED_PREFIXES
        if not schema.name.lower().startswith(prefixes) and (
            schema.layer not in _LAYERED or schema.layer.lower() + "_" not in prefixes
        ):
            return []
        if schema.partition_columns:
            return []
        if any(
            key.lower() == "connector" and value.lower() in _STREAMING_CONNECTORS
            for key, value in schema.properties.items()
        ):
            return []

        return [
            make_diagnostic(
                self.spec,
                stmt,
                stmt.start_line,
                f"Layered table `{schema.name}` does not define `PARTITION BY` / `PARTITIONED BY`.",
                "Partition by a date column (e.g. `PARTITION BY RANGE(dt) ()` or `PARTITIONED BY (dt)`).",
            )
        ]


class PaimonLakehouseConfigRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH104",
        severity=Severity.WARNING,
        title="Incomplete Paimon lakehouse operational properties",
        description="Paimon tables should configure snapshot retention and (for primary-key tables) changelog-producer.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        schema = _table_model_schema(stmt)
        if schema is None:
            return []
        props = {key.lower(): value for key, value in schema.properties.items()}
        if schema.engine != "paimon" and props.get("connector", "").lower() != "paimon":
            return []
        missing: list[str] = []
        is_pk = schema.table_model == "PRIMARY" or "primary-key" in props
        if is_pk and "changelog-producer" not in props:
            missing.append("changelog-producer")
        if "snapshot.time-retained" not in props and "snapshot.num-retained.max" not in props:
            missing.append("snapshot.time-retained")

        if not missing:
            return []

        line = find_line_in_statement(stmt, _WITH_PROPERTIES_RE)
        extra = ""
        if str(schema.bucket_count) == "-1":
            extra = (
                " Note: `bucket = '-1'` (dynamic bucket) also increases Flink state memory usage."
            )
        suggested = [
            "Set `'changelog-producer' = 'lookup'` (or `'input'`) for streaming reads."
            if key == "changelog-producer"
            else "Set `'snapshot.time-retained' = '7 d'` to bound storage."
            for key in missing
        ]
        return [
            make_diagnostic(
                self.spec,
                stmt,
                line,
                f"Paimon table `{schema.name}` is missing recommended properties: {', '.join(missing)}.{extra}",
                " ".join(suggested),
            )
        ]


class MissingCommentsRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH105",
        severity=Severity.INFO,
        title="Missing table or column comments",
        description="Missing documentation hurts discoverability and causes AI agents to misinterpret columns.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        schema = _table_model_schema(stmt)
        if not schema or not schema.columns:
            return []

        missing_cols = sum(1 for col in schema.columns.values() if not col.comment)
        ratio = missing_cols / len(schema.columns)
        if schema.comment and ratio <= 0.5:
            return []

        reasons: list[str] = []
        if not schema.comment:
            reasons.append("missing table COMMENT")
        if ratio > 0.5:
            reasons.append(f"{missing_cols}/{len(schema.columns)} columns lack COMMENT")

        return [
            make_diagnostic(
                self.spec,
                stmt,
                stmt.start_line,
                f"Table `{schema.name}` has incomplete metadata documentation ({'; '.join(reasons)}).",
                "Add a descriptive table COMMENT and column COMMENTs for core business keys and metrics.",
            )
        ]


class SkewedBucketKeyRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH106",
        severity=Severity.WARNING,
        title="Bucket key uses partition or low-cardinality column",
        description="Hashing solely on partition date or status flags concentrates all writes into a single bucket per partition.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        schema = _table_model_schema(stmt)
        if schema is None:
            return []
        props = {key.lower(): value for key, value in schema.properties.items()}
        is_paimon = schema.engine == "paimon" or props.get("connector", "").lower() == "paimon"
        paimon_key = props.get("bucket-key", "") if is_paimon else ""
        bucket_columns = schema.bucket_columns
        if paimon_key:
            bucket_columns = [name.strip('`" ') for name in paimon_key.split(",") if name.strip()]
        if not bucket_columns:
            return []

        extra_part = set(config.audit.partition_columns) if config is not None else set()
        low_card_set = _LOW_CARD_OR_DATE_COLS | extra_part | schema.partition_set
        if all(column.lower() in low_card_set for column in bucket_columns):
            keys = ", ".join(bucket_columns)
            line = find_line_in_statement(stmt, "bucket-key" if paimon_key else "DISTRIBUTED BY")
            distribution = (
                f"sets `'bucket-key' = '{keys}'`"
                if paimon_key
                else f"distributes by `HASH({keys})`"
            )
            return [
                make_diagnostic(
                    self.spec,
                    stmt,
                    line,
                    f"Table `{schema.name}` {distribution}, which is a partition/low-cardinality key.",
                    "Distribute by a high-cardinality join/lookup key (e.g. `order_id` or `user_id`) to avoid severe bucket skew.",
                )
            ]
        return []


DDL_RULES: list[AuditRule] = [
    DorisUniqueMowRule(),
    DorisBucketSizingRule(),
    MissingPartitionRule(),
    PaimonLakehouseConfigRule(),
    MissingCommentsRule(),
    SkewedBucketKeyRule(),
]
