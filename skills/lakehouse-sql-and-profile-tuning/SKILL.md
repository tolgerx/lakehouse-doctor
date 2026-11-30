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
```

Or via MCP: call `audit_sql(path="<project_dir>")`.

Fix all `CRITICAL` findings (`LH201`–`LH203`, `LH206`) and `WARNING` findings (`LH204`, `LH205`, `LH207`, `LH208`):
- Replace `DATE_FORMAT(dt, ...)` in `WHERE` with half-open range predicates (`dt >= ... AND dt < ...`).
- Align mismatched JOIN key types (`CAST(o.user_id AS BIGINT) = u.id`) or fix the DDL.
- Replace `SELECT *` and positional `INSERT` with explicit column lists.

## Part B: Diagnosing Slow Query Profiles

Never read thousands of raw Profile lines directly into context. Compress and diagnose first:

```bash
lh-doctor profile <profile.txt> --format ai-json
lh-doctor profile <profile.txt> --format html --output profile_report.html
```

Or via MCP: call `analyze_profile(file_path="<profile.txt>", compact=true)`.

Apply fixes by finding code:
- **`LP001` (Skew)**: Filter `NULL`/hot keys before `JOIN`/`GROUP BY`, or salt hot keys.
- **`LP002` (Bottleneck)**: Pre-aggregate or leverage Materialized Views / Colocate Joins.
- **`LP003` (Low Scan Selectivity)**: Tighten partition filters, add inverted/bloom indexes, or reorder prefix keys.
- **`LP004` / `LP005` (Broadcast / Memory Spill)**: Replace `BROADCAST` with `/*+ [shuffle] */` or colocate bucket keys, and prune unused columns early.
- **`LP006` (Heavy Exchange)**: Align table bucket keys with join/group keys to enable Colocate execution.
