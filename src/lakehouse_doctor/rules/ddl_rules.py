"""DDL modeling and configuration audit rules (LH101 - LH106)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ..catalog import parse_table_ddl
from ..models import Catalog, Diagnostic, ParsedStatement, Severity
from ..parser import find_line_in_statement
from .base import AuditRule, RuleSpec, make_diagnostic

if TYPE_CHECKING:
    from ..config import DoctorConfig

_LAYERED_PREFIXES = ("ods_", "dwd_", "dws_", "ads_")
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


class DorisUniqueMowRule(AuditRule):
    spec = RuleSpec(
        rule_id="LH101",
        severity=Severity.WARNING,
        title="Unique Key missing Merge-on-Write",
        description="Doris/StarRocks Unique Key tables perform best on queries when Merge-on-Write is enabled.",
    )

    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        schema = parse_table_ddl(stmt)
        if not schema or schema.engine not in {"doris", "starrocks"}:
            return []
        if schema.table_model != "UNIQUE":
            return []

        mow = schema.properties.get("enable_unique_key_merge_on_write", "").lower()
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
        schema = parse_table_ddl(stmt)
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
        if schema.bucket_count == 1 and not schema.name.lower().startswith("dim_"):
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
        schema = parse_table_ddl(stmt)
        if not schema or not schema.columns:
            # CTAS / CREATE TABLE LIKE inherit the source schema and partitioning; nothing to judge here
            return []
        prefixes = config.audit.layered_prefixes if config is not None else _LAYERED_PREFIXES
        if not schema.name.lower().startswith(prefixes):
            return []
        if schema.partition_columns:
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
        schema = parse_table_ddl(stmt)
        if not schema or schema.engine != "paimon":
            return []

        missing: list[str] = []
        is_pk = schema.table_model == "PRIMARY" or "primary-key" in schema.properties
        if is_pk and "changelog-producer" not in schema.properties:
            missing.append("changelog-producer")
        if (
            "snapshot.time-retained" not in schema.properties
            and "snapshot.num-retained.max" not in schema.properties
        ):
            missing.append("snapshot.time-retained")

        if not missing:
            return []

        line = find_line_in_statement(stmt, re.compile(r"\bWITH\s*\(", re.IGNORECASE))
        extra = ""
        if str(schema.bucket_count) == "-1":
            extra = (
                " Note: `bucket = '-1'` (dynamic bucket) also increases Flink state memory usage."
            )
        return [
            make_diagnostic(
                self.spec,
                stmt,
                line,
                f"Paimon table `{schema.name}` is missing recommended properties: {', '.join(missing)}.{extra}",
                "Set `'changelog-producer' = 'lookup'` (or `'input'`) and `'snapshot.time-retained' = '7 d'` to bound storage & support streaming reads.",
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
        schema = parse_table_ddl(stmt)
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
        schema = parse_table_ddl(stmt)
        if not schema or not schema.bucket_columns:
            return []

        partition_set = {c.lower() for c in schema.partition_columns}
        extra_part = set(config.audit.partition_columns) if config is not None else set()
        low_card_set = _LOW_CARD_OR_DATE_COLS | extra_part
        bucket_lower = [c.lower() for c in schema.bucket_columns]

        if all(c in partition_set or c in low_card_set for c in bucket_lower):
            line = find_line_in_statement(stmt, "DISTRIBUTED BY")
            return [
                make_diagnostic(
                    self.spec,
                    stmt,
                    line,
                    f"Table `{schema.name}` distributes by `HASH({', '.join(schema.bucket_columns)})`, which is a partition/low-cardinality key.",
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
