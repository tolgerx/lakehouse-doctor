---
name: lakehouse-sql-and-profile-tuning
description: Audit ETL SQL scripts against project DDL schemas and diagnose Doris/StarRocks Query Profile texts for skew, memory blowups, and scan bottlenecks using lh-doctor.
---

# Lakehouse SQL Audit & Query Profile Tuning

Use this skill when writing/reviewing `INSERT` / `SELECT` ETL SQL or optimizing slow queries from Doris/StarRocks `Query Profile` logs.

## Part A: Pre-Deployment Schema-Aware SQL Audit

Always run `lh-doctor` across the full project directory (containing both DDLs and DMLs) so cross-table type mismatches and missing partition predicates are caught:

```bash
lh-doctor audit <project_dir>
# Optional read-only FE optimizer EXPLAIN check (LE001):
lh-doctor audit <project_dir> --dsn "mysql://ro:pwd@fe-host:9030/db" --explain
```

Or via MCP: call `audit_sql(path="<project_dir>")` (set `LH_DOCTOR_DSN` in the environment and pass `explain=true` if live read-only FE validation is desired).

Verify findings (`LH001`, `LH101`–`LH106`, `LH201`–`LH212`, `LE001`) against the query's actual engine and intent before editing:
- Apply concrete fixes for confirmed issues: syntax errors (`LH001`), unknown column references (`LH210`), mismatched `INSERT` column counts/types (`LH211`), unpartitioned `INSERT OVERWRITE` (`LH212`), `DATE_FORMAT(dt, ...)` in `WHERE` (replace with half-open range predicates `dt >= ... AND dt < ...`), mismatched JOIN key types (`CAST(...)` or DDL fix), and `SELECT *` / positional `INSERT`.
- Do not blindly rewrite valid SQL just to clear an alert; for intentional exceptions or engine-specific constructs, suppress ONLY with an explicit documented reason (e.g. `-- lh-doctor: disable=LHxxx -- reason: <justification>`, `disable-next-line`, or `-- noqa: LHxxx -- reason: <justification>`). Never suppress warnings merely to inflate scores or silence unverified findings.

## Part B: Diagnosing Slow Query Profiles

Never read thousands of raw Profile lines directly into context. Compress and diagnose first:

```bash
lh-doctor profile <profile.txt> --format ai-json
lh-doctor profile <profile.txt> --format html --output profile_report.html
# Compare before vs after tuning:
lh-doctor profile <before.txt> --diff <after.txt>
```

Or via MCP: call `analyze_profile(file_path="<profile.txt>", compact=true)` or `compare_profiles(...)`.

Apply fixes by finding code (`LP001`–`LP009`):
- **`LP001` (Skew)**: Filter `NULL`/hot keys before `JOIN`/`GROUP BY`, or salt hot keys.
- **`LP002` (Bottleneck)**: Pre-aggregate or leverage Materialized Views / Colocate Joins.
- **`LP003` (Low Scan Selectivity)**: Tighten partition filters, add inverted/bloom indexes, or reorder prefix keys.
- **`LP004` / `LP005` (Broadcast / Memory Spill)**: Replace `BROADCAST` with `/*+ [shuffle] */` or colocate bucket keys, and prune unused columns early.
- **`LP006` (Heavy Exchange)**: Align table bucket keys with join/group keys to enable Colocate execution.
- **`LP007` (Pipeline Wait Stall)**: Inspect upstream join build/shuffle bottlenecks or adjust slow `runtime_filter_wait_time_ms` / `runtime_filter_type` settings.
- **`LP008` (Inverted Hash Join Build/Probe)**: Put the smaller table on the build/right side, run `ANALYZE TABLE` to refresh optimizer stats, or use a `LEADING`/`SHUFFLE` hint.
- **`LP009` (Low Pre-Aggregation Reduction)**: High-cardinality `GROUP BY` keys bypass local pre-aggregation; verify `GROUP BY` keys, `streaming_preaggregation_mode`, or `BITMAP`/`HLL` for `COUNT(DISTINCT)`.
