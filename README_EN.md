# Lakehouse Doctor (`lh-doctor`)

[![CI](https://github.com/tolgerx/lakehouse-doctor/actions/workflows/ci.yml/badge.svg)](https://github.com/tolgerx/lakehouse-doctor/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/lakehouse-doctor.svg)](https://pypi.org/project/lakehouse-doctor/)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[简体中文](README.md) | **English**

**Offline SQL auditor, column impact analyzer, and Query Profile analyzer for Apache Doris & StarRocks (with Paimon DDL checks), delivered as a CLI and read-only stdio MCP server.**

Run schema-aware SQL checks, trace column-level lineage across ETL layers, and triage exported Query Profiles locally or in CI without live cluster credentials.

![Lakehouse Doctor Demo](assets/demo-overview.svg)

---

## Quick Start

### CLI Installation

```bash
pip install lakehouse-doctor

# Optional: enable read-only FE schema backfill and EXPLAIN checks (--dsn / --explain)
pip install "lakehouse-doctor[online]"
```

```bash
# 1. Analyze an exported Doris / StarRocks Query Profile (or diff before/after runs)
lh-doctor profile slow_profile.txt
lh-doctor profile slow_profile.txt --format ai-json
lh-doctor profile before.txt --diff after.txt

# 2. Run a schema-aware static SQL audit on a file or directory
lh-doctor audit ./sql --fail-on none

# 3. Record a baseline, then audit PR changes + downstream DDL impact with SARIF output
lh-doctor audit ./sql --write-baseline .lh-baseline.json
lh-doctor audit ./sql --since origin/main --baseline .lh-baseline.json --format json --sarif-out lh-audit.sarif
```

### Coding Agent Integration (stdio MCP + Skills)

Register `lh-doctor mcp` (or `uvx lakehouse-doctor mcp`) in your MCP client configuration (see [`examples/mcp_config.json`](examples/mcp_config.json)):

```json
{
  "mcpServers": {
    "lakehouse-doctor": {
      "command": "uvx",
      "args": ["lakehouse-doctor", "mcp"]
    }
  }
}
```

The repository also ships domain [`skills/`](skills) and [`.claude/commands/`](.claude/commands) built around the server's read-only tools (`audit_sql`, `inspect_catalog`, `trace_impact`, `analyze_profile`, `compare_profiles`, `generate_dqc`) and `rules/catalog` resource. Tool responses always return JSON text in `content` and attach `structuredContent` when MCP protocol `2025-06-18` is negotiated.

### Try the Sample Project

```bash
git clone https://github.com/tolgerx/lakehouse-doctor.git
cd lakehouse-doctor

lh-doctor audit examples/ecommerce_lakehouse --fail-on none
lh-doctor impact examples/ecommerce_lakehouse --column ods_orders.pay_amount
lh-doctor lineage examples/ecommerce_lakehouse --format html --output lineage.html
lh-doctor profile examples/profiles/doris_skewed_broadcast_join.txt
lh-doctor profile examples/profiles/doris_skewed_broadcast_join.txt --diff examples/profiles/doris_skewed_broadcast_join_tuned.txt
```

---

## Features

### 1. Schema-Aware SQL Audit & Offline Catalog (`audit` / `catalog`)

- **In-memory catalog**: Parses `CREATE TABLE`, CTAS, `ALTER TABLE`, and session context (`USE CATALOG`, `USE`, `SWITCH`) across SQL files. When table definitions live outside Git, pass `--dsn` for read-only FE metadata backfill of missing tables.
- **20 static rules + Jinja branch expansion**: Audits syntax (`LH001`), DDL modeling (`LH101`–`LH106`), and DML semantics (`LH201`–`LH213`). Expands Jinja conditional branches (`{% if / elif / else %}`) up to 16 combinations and sanitizes scheduler placeholders (`${var}`, `#{var}`, `$[...]`, `{{ ref(...) }}`).
- **Explicit coverage reporting**: Reports `coverage.complete`, missing or ambiguous tables, duplicate DDL conflicts (`schema_conflicts`), fallback normalization counts, inline suppressions, and unexpanded dynamic template blocks (`for` / `macro` / >16 combinations). Pass `--strict-coverage` to exit non-zero whenever `coverage.complete` is `false`.
- **Incremental audits & baselines**: `--since` and `--changed-files` rebuild the project catalog and scope findings to changed files plus transitive DDL dependents. `--baseline` filters accepted findings by statement-context fingerprints.

### 2. Offline Query Profile Analysis & Diff (`profile`)

- Parses exported Doris (2.x–4.x) and StarRocks 3.x text profiles to flag instance skew (`LP001`), dominant bottleneck operators (`LP002`), low-selectivity scans (`LP003`), heavy `BROADCAST` joins (`LP004`), memory/spill pressure (`LP005`), shuffle overhead (`LP006`), pipeline stalls (`LP007`), inverted hash join sides (`LP008`), and low pre-aggregation reduction (`LP009`).
- `--diff` compares baseline and tuned profiles and sets `comparable = false` (clearing `speedup_ratio`, `delta_total_ms`, and `operator_diffs`) when engines differ or no operators match.
- `--format ai-json` compacts output under a character budget for agent context windows.

### 3. Column Lineage & Impact Analysis (`lineage` / `impact`)

- Resolves table edges, view pass-throughs, and `DIRECT` / `DERIVED` / `FILTER` column edges across files, supporting both downstream impact and `--upstream` root-cause traversal.
- Renders text, JSON, Mermaid, and self-contained interactive HTML. Skips unreliable positional edges—and emits explicit `warnings`—on mismatched `UNION` branches, `INSERT` column-count mismatches, conflicting conditional DDLs, or `SELECT *` from unknown tables.

### 4. Single-Table Starter DQC Templates (`dqc`)

- Generates single-table SQL assertions (partition freshness, primary/unique key duplicates, `NOT NULL`, and non-negative metrics) from discovered catalog schemas.

---

## Example Output

### `lh-doctor audit examples/ecommerce_lakehouse --fail-on none`

```text
Lakehouse Doctor Audit  (files: 8, catalog tables: 5)
Summary: 3 CRITICAL | 9 WARNING | 1 INFO
Coverage: clean=8, normalized=0, parse_errors=0, missing_tables=0, ambiguous=0, suppressed=0, indeterminate=0

[CRITICAL] LH203 dml/01_dwd_load_order_detail.sql:13 - Implicit type cast in JOIN/WHERE comparison
  SQL:  ON o.user_id = u.id
  Why:  Implicit cast in `o.user_id = u.id`: `ods_orders.user_id` (VARCHAR(64)) vs `ods_users.id` (BIGINT).
  Fix:  Align column types in DDL or explicitly `CAST(o.user_id AS BIGINT)` before joining.

[CRITICAL] LH201 dml/01_dwd_load_order_detail.sql:15 - Partition pruning disabled by function wrap
  SQL:  WHERE DATE_FORMAT(o.dt, '%Y-%m') = '2026-11'
  Why:  Partition column `o.dt` is wrapped in `TIME_TO_STR(CAST(o.dt AS TIMESTAMP), '%Y-%m')`, disabling partition pruning.
  Fix:  Rewrite using a half-open range predicate directly on `o.dt` (e.g. `o.dt >= '2026-11-01' AND o.dt < '2026-12-01'`).

[CRITICAL] LH202 dml/03_ads_gmv_report.sql:4 - Missing partition filter on partitioned table
  SQL:  SELECT * FROM dws_user_order_1d
  Why:  Partitioned table `dws_user_order_1d` (partitioned by `dt`) is scanned without a partition predicate.
  Fix:  Add a filter on `dt` in `WHERE` (or `JOIN ... ON` for outer-joined tables).
```

### `lh-doctor impact examples/ecommerce_lakehouse --column ods_orders.pay_amount`

```text
Impact Analysis (downstream): ods_orders.pay_amount -> 3 affected target(s)

  [Hop 1 | DWD] dwd_order_detail.pay_amount [DIRECT]
    Path: ods_orders.pay_amount -> dwd_order_detail.pay_amount
  [Hop 2 | DWS] dws_user_order_1d.total_gmv [DERIVED]
    Path: ods_orders.pay_amount -> dwd_order_detail.pay_amount -> dws_user_order_1d.total_gmv
  [Hop 3 | ADS] ads_gmv_dashboard.total_gmv [DERIVED]
    Path: ods_orders.pay_amount -> dwd_order_detail.pay_amount -> dws_user_order_1d.total_gmv -> ads_gmv_dashboard.total_gmv
```

### `lh-doctor profile examples/profiles/doris_skewed_broadcast_join.txt`

```text
Lakehouse Doctor Query Profile  (engine: DORIS, total: 14.82s, operators: 5, findings: 6)
Query ID: 9f4c2b8a-7e11-4d3a-9c52-88a1e72b1104

[CRITICAL] LP001 Fragment 1 / HASH_JOIN_OPERATOR (id=4) - Severe instance data skew
  Why: Operator `HASH_JOIN_OPERATOR (id=4)` exhibits 7.9x time skew (max=9820ms vs avg=1240ms) and 8.7x row skew.
[CRITICAL] LP002 Fragment 1 / HASH_JOIN_OPERATOR (id=4) - Dominant execution bottleneck operator
  Why: Operator `HASH_JOIN_OPERATOR (id=4)` accounts for 64.8% of operator max time (max=9820ms).
[CRITICAL] LP004 Fragment 1 / HASH_JOIN_OPERATOR (id=4) - Heavy BROADCAST join memory/fan-out risk
  Why: BROADCAST join `HASH_JOIN_OPERATOR (id=4)` reached 2.85 GB peak memory and processed 84.5M probe/read rows.
```

---

## Rules Reference

| Rule ID | Severity | Scope | Description |
| :--- | :--- | :--- | :--- |
| `LH001` | `CRITICAL` | Syntax | SQL parse error, unknown column type, or malformed DDL/DML syntax |
| `LH101` | `WARNING` | DDL (Doris/SR) | `UNIQUE KEY` table missing `enable_unique_key_merge_on_write = "true"` |
| `LH102` | `WARNING` | DDL (Doris/SR) | `BUCKETS > 64` or `BUCKETS 1` on non-`dim_` tables |
| `LH103` | `WARNING` | DDL | Layered table (`ods_`/`dwd_`/`dws_`/`ads_`) missing partition clause |
| `LH104` | `WARNING` | DDL (Paimon) | Missing `changelog-producer` or `snapshot.time-retained` / `snapshot.num-retained.max` |
| `LH105` | `INFO` | DDL | Missing table `COMMENT` or >50% of columns missing `COMMENT` |
| `LH106` | `WARNING` | DDL (Doris/SR) | `DISTRIBUTED BY HASH(...)` uses solely partition, date, or low-cardinality columns |
| `LH201` | `CRITICAL` | DML | Partition column wrapped in function or arithmetic inside `WHERE` / `JOIN ON` |
| `LH202` | `CRITICAL` | DML | Query or filtered `DELETE` / `UPDATE` on a partitioned table without a partition predicate |
| `LH203` | `CRITICAL` | DML | Incompatible comparisons in `WHERE`, `JOIN ON`, `HAVING`, or `SELECT` projections (including `CASE WHEN`) |
| `LH204` | `WARNING` | DML | `SELECT *` used in ETL query (excludes `COUNT(*)`) |
| `LH205` | `WARNING` | DML | `INSERT INTO` / `INSERT OVERWRITE` omits explicit target column list |
| `LH206` | `CRITICAL` | DML | Unconstrained `CROSS JOIN`, missing `ON`/`USING`, or trivial `ON 1 = 1` |
| `LH207` | `WARNING` | DML | Top-level `ORDER BY` without `LIMIT` |
| `LH208` | `WARNING` | DML | Multiple `COUNT(DISTINCT ...)` aggregations in a single `SELECT` |
| `LH209` | `INFO` | DML | Leading wildcard `LIKE '%...'` pattern |
| `LH210` | `CRITICAL` | DML | Unknown column in a resolved catalog table, CTE, or derived table |
| `LH211` | `CRITICAL`/`WARNING` | DML | Missing `INSERT` target column, `SELECT`/`UNION` count mismatch, positional type mismatch, numeric narrowing, or string truncation risk |
| `LH212` | `WARNING` | DML | `INSERT OVERWRITE` on a partitioned table without `PARTITION (...)` |
| `LH213` | `CRITICAL` | DML | `DELETE` or `UPDATE` with a missing or trivial `WHERE`, `TRUNCATE TABLE`, or non-temporary `DROP TABLE` / `DROP DATABASE` / `DROP SCHEMA` |
| `LP001` | `CRITICAL`/`WARNING` | Profile | Instance data skew (`>= 3x` time or row skew) |
| `LP002` | `CRITICAL`/`WARNING` | Profile | Dominant execution bottleneck operator (`>= 40%` time share or `>= 5s`) |
| `LP003` | `WARNING` | Profile | Large scan with low filter selectivity (`< 20%` on `>= 10M` rows) |
| `LP004` | `CRITICAL`/`WARNING` | Profile | Heavy `BROADCAST` join memory/fan-out risk |
| `LP005` | `CRITICAL`/`WARNING` | Profile | High operator peak memory (`>= 1.5 GB`) or disk spill |
| `LP006` | `WARNING` | Profile | Heavy network shuffle / exchange traffic |
| `LP007` | `CRITICAL`/`WARNING` | Profile | Pipeline dependency or runtime filter wait stall |
| `LP008` | `CRITICAL`/`WARNING` | Profile | Inverted Hash Join build/probe sides |
| `LP009` | `CRITICAL`/`WARNING` | Profile | Low pre-aggregation reduction ratio |
| `LE001` | `CRITICAL` | Online EXPLAIN | SQL/metadata error reported by Doris/StarRocks FE under read-only `--dsn --explain` |

---

## Configuration & CI

- **Project config**: Run `lh-doctor init` to create `.lh-doctor.toml` (see [`.lh-doctor.toml.example`](examples/.lh-doctor.toml.example)).
- **Inline suppressions**: Annotate deliberate exceptions with `-- lh-doctor: disable=LH203 -- reason: <why>`, `disable-next-line=...`, `disable-file=...`, or `-- noqa`.
- **GitHub Actions**: Copy [`.github/workflows/sql-guard-template.yml`](.github/workflows/sql-guard-template.yml) to run incremental audits on PRs, post summary comments, and upload SARIF.

## Scope & Limitations

- **Intended use**: Designed for local self-checks, read-only coding agent verification, Query Profile triage, and advisory PR review comments. Enable `--strict-coverage` if you want incomplete schemas or suppressions to fail CI.
- **Caching & incremental scope**: SQL parsing uses both an in-process LRU cache and a versioned per-directory/dialect disk bundle cache (disable via `LH_DOCTOR_NO_CACHE=1` or override location via `LH_DOCTOR_CACHE_DIR`), while MCP caches project bundles in-memory. `--since` and `--changed-files` still build the full catalog before scoping diagnostics and online checks to changed and downstream-impacted files.
- **Paimon DDL & online validation**: Paimon DDLs are parsed via Spark/Hive dialect fallbacks for structural checks rather than native Flink planner, watermark, or state validation. For full optimizer checks on Doris/StarRocks, pass a read-only FE `--dsn --explain` (`coverage.online_explain` records succeeded plans and skipped statements).

---

## License

[MIT](LICENSE)
