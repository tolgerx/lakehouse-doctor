---
name: doris-starrocks-modeling
description: Design and validate Apache Doris and StarRocks table DDLs (Duplicate, Unique, Aggregate, Primary Key), dynamic partitioning, bucket sizing, and inverted indexes with deterministic lh-doctor verification.
---

# Doris & StarRocks Modeling Advisor

Use this skill whenever designing, reviewing, or refactoring `CREATE TABLE` DDLs for Apache Doris or StarRocks.

## Modeling Workflow

1. **Choose the right table model**:
   - **Event / log / append-only facts**: `DUPLICATE KEY(...)`
   - **Mutable / CDC upsert entities (orders, users)**: Doris `UNIQUE KEY(...)` with `"enable_unique_key_merge_on_write" = "true"`, or StarRocks `PRIMARY KEY(...)`.
   - **Pre-aggregated metrics (DWS/ADS)**: `AGGREGATE KEY(...)` with explicit `SUM` / `REPLACE_IF_NOT_NULL` / `MAX` / `BITMAP_UNION` / `HLL_UNION`.
2. **Separate Partition Key from Bucket Key**:
   - Partition by time (`PARTITION BY RANGE(dt) ()`) with `dynamic_partition.enable = "true"` for layered tables (`ods_`, `dwd_`, `dws_`, `ads_`).
   - Distribute by a high-cardinality join/lookup key (`DISTRIBUTED BY HASH(order_id)` or `HASH(user_id)`), **never** solely by `dt` or low-cardinality status flags.
   - Target **100 MB – 1 GB per tablet** (typically `BUCKETS 4`–`32` or `BUCKETS AUTO` on Doris 2.x+).
3. **Document Every Table & Column**:
   - Add table and column `COMMENT`s so downstream analysts and AI agents do not misinterpret business keys or units.

## Mandatory Deterministic Verification Loop

Before delivering any DDL, verify it with `lh-doctor`:

```bash
lh-doctor audit <sql_dir_or_file> --fail-on warning
lh-doctor catalog <sql_dir_or_file>
```

Or via MCP tools: call `audit_sql` followed by `inspect_catalog`. Fix all `LH101`–`LH106` findings until 0 warnings remain. See [modeling-checklist.md](references/modeling-checklist.md) for property templates.
