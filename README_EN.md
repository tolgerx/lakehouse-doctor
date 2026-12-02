# Lakehouse Doctor (`lh-doctor`)

[![CI](https://github.com/tolgerx/lakehouse-doctor/actions/workflows/ci.yml/badge.svg)](https://github.com/tolgerx/lakehouse-doctor/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/lakehouse-doctor.svg)](https://pypi.org/project/lakehouse-doctor/)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[简体中文](README.md) | **English**

**Offline SQL static auditor, cross-file column lineage analyzer, Query Profile profiler, DQC generator, and MCP server for Apache Doris, StarRocks, Apache Paimon, and Flink SQL.**

`lakehouse-doctor` parses project `CREATE TABLE` DDLs into an in-memory catalog to run schema-aware AST checks, column-level impact analysis, and Query Profile diagnostics without connecting to a live cluster.

![Lakehouse Doctor Demo](assets/demo-overview.svg)

---

## Features

- **`catalog`**: Builds an order-independent offline metadata catalog from `CREATE TABLE`, CTAS, and `ALTER TABLE` statements (preserving 3-part `catalog.db.table` namespaces and `USE` / `USE CATALOG` session context), with selective `--dsn` backfill for missing tables.
- **`audit`**: Preprocesses scheduler templates (`${biz_date}`, `#{dt}`, `{{ ds }}`, `{{ ref(...) }}`, `{% if %}`) at file scope before splitting while preserving line numbers, supports GB18030/UTF-8 and `#` comments, checks `LH001` & `LH101`–`LH212`, surfaces an explicit `coverage` contract (missing/ambiguous tables, normalized fallbacks, indeterminate template predicates, and suppression reasons), and supports incremental `--since` / `--changed-files`, `--baseline`, Text/`json`/`ai-json`/SARIF (`--sarif-out`), plus optional `--explain` (`LE001`).
- **`lineage` / `impact`**: Traces table and column lineage across views, CTEs, `LATERAL VIEW`, `SELECT *` (halting positional shifts on unknown `*`), and `UNION ALL`; `impact` fails loudly with candidates on ambiguous table names instead of returning 0 matches silently.
- **`profile`**: Diagnoses Doris (2.x–4.x & legacy nodes) and StarRocks 3.x Query Profiles (including real memory counters such as `HashTableMemoryUsage`, `LP001`–`LP009`), returning non-zero exit codes on unparseable input, checking `--diff` comparability, and enforcing strict output budgets for `--format ai-json`.
- **`dqc`**: Generates runnable SQL assertions for freshness, key uniqueness, null-rate, non-negative metrics, and lineage reconciliation.
- **`mcp` & `skills/`**: Stdlib stdio MCP server (`lh-doctor mcp`) with resident project cache, `-32700` parse-error resilience, `structuredContent`, tool `annotations`, and a `rules/catalog` resource.

### Scope & Limitations

- **Offline DDL scope**: Type checks (`LH203`/`LH211`), unknown-column checks (`LH210`), and partition checks (`LH202`) depend on project DDLs (or `--dsn` backfill); unresolved/ambiguous tables and dynamic template predicates are recorded explicitly under `coverage` instead of silently passing or misfiring.
- **Dialect approximations**: Flink SQL and Paimon statements rely on Spark/Hive dialect fallbacks plus engine syntax normalization. Validate complex watermarks, runtime state, and actual partition pruning with `--explain` or your target engine.
- **Gradual adoption**: Generate an initial baseline (`lh-doctor audit ./sql --write-baseline .lh-baseline.json`) or run `--fail-on none` before enabling PR blocking with `--since origin/main`. The scorecard is a heuristic summary only, not an optimization target.

---

## Quick Start

### Option 1: CLI Installation & Core Workflows

```bash
pip install lakehouse-doctor
# Optional: enable read-only live FE backfill & EXPLAIN (--dsn / --explain)
pip install "lakehouse-doctor[online]"

# Or run with uvx without installing
uvx lakehouse-doctor --help
```

Common workflows:

```bash
# Audit only SQL files changed in a PR (while resolving full repo DDLs), writing JSON + SARIF in one pass
lh-doctor audit ./sql --since origin/main --format json --sarif-out lh-audit.sarif

# Baseline legacy repos and report only new issues
lh-doctor audit ./sql --write-baseline .lh-baseline.json
lh-doctor audit ./sql --baseline .lh-baseline.json

# Budgeted AI JSON profile summaries
lh-doctor profile slow_profile.txt --format ai-json
lh-doctor profile before.txt --diff after.txt --format ai-json
```

Try the included 4-layer Paimon + Doris demo (`examples/ecommerce_lakehouse`) and sample Query Profiles (`examples/profiles`):

```bash
git clone https://github.com/tolgerx/lakehouse-doctor.git
cd lakehouse-doctor
lh-doctor catalog examples/ecommerce_lakehouse
lh-doctor audit examples/ecommerce_lakehouse
lh-doctor impact examples/ecommerce_lakehouse --column ods_orders.pay_amount
lh-doctor impact examples/ecommerce_lakehouse --column ads_gmv_dashboard.total_gmv --upstream
lh-doctor lineage examples/ecommerce_lakehouse --format html --output lineage.html
lh-doctor profile examples/profiles/doris_skewed_broadcast_join.txt
lh-doctor profile examples/profiles/doris_skewed_broadcast_join.txt --diff examples/profiles/doris_skewed_broadcast_join_tuned.txt
lh-doctor dqc examples/ecommerce_lakehouse --table dwd_order_detail
```

### Option 2: Connect via MCP in Coding Agents (Optional)

Register `lh-doctor mcp` (or `uvx lakehouse-doctor mcp`) as a read-only stdio evidence tool (see [`examples/mcp_config.json`](examples/mcp_config.json) and [`skills/`](skills)):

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

---

## Example Outputs

### `lh-doctor audit examples/ecommerce_lakehouse`

```text
Lakehouse Doctor Audit  (files: 8, catalog tables: 5)
Summary: 3 CRITICAL | 9 WARNING | 1 INFO
Health Score: 8/100 (Grade F)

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

### `lh-doctor dqc examples/ecommerce_lakehouse --table dwd_order_detail`

```sql
SELECT
    'DQC_PK_UNIQUE_DWD_ORDER_DETAIL' AS check_id,
    'dwd_order_detail' AS table_name,
    COUNT(*) - COUNT(DISTINCT CONCAT_WS('#', order_id, dt)) AS metric_value,
    CASE WHEN COUNT(*) = COUNT(DISTINCT CONCAT_WS('#', order_id, dt)) THEN 'PASS' ELSE 'FAIL' END AS status
FROM dwd_order_detail WHERE dt = '${biz_date}';
```

---

## Rules Reference

| Rule ID | Severity | Scope | Description |
| :--- | :--- | :--- | :--- |
| `LH001` | `CRITICAL` | Syntax | SQL syntax error or unrecognized statement keyword |
| `LH101` | `WARNING` | DDL (Doris/SR) | `UNIQUE KEY` table missing `enable_unique_key_merge_on_write = "true"` |
| `LH102` | `WARNING` | DDL (Doris/SR) | `BUCKETS > 64` (tablet proliferation) or `BUCKETS 1` on non-`dim_` table |
| `LH103` | `WARNING` | DDL | Layered table (`ods_`/`dwd_`/`dws_`/`ads_`) missing partition clause |
| `LH104` | `WARNING` | DDL (Paimon) | Missing `changelog-producer` or `snapshot.time-retained` / `snapshot.num-retained.max` |
| `LH105` | `INFO` | DDL | Missing table `COMMENT` or >50% columns missing `COMMENT` |
| `LH106` | `WARNING` | DDL (Doris/SR) | `DISTRIBUTED BY HASH(...)` uses solely partition/date/low-cardinality columns |
| `LH201` | `CRITICAL` | DML | Partition column wrapped in function/arithmetic inside `WHERE` or `JOIN ON` |
| `LH202` | `CRITICAL` | DML | Partitioned catalog table scanned without any partition filter |
| `LH203` | `CRITICAL` | DML | Implicit type cast across incompatible column families in `JOIN`/`WHERE` |
| `LH204` | `WARNING` | DML | `SELECT *` used in ETL query (excludes `COUNT(*)`) |
| `LH205` | `WARNING` | DML | `INSERT INTO` / `INSERT OVERWRITE` omits explicit target column list |
| `LH206` | `CRITICAL` | DML | Unconstrained `CROSS JOIN`, missing `ON`/`USING`, or trivial `ON 1 = 1` |
| `LH207` | `WARNING` | DML | Top-level `ORDER BY` without `LIMIT` |
| `LH208` | `WARNING` | DML | Multiple `COUNT(DISTINCT ...)` aggregations in a single `SELECT` |
| `LH209` | `INFO` | DML | Leading wildcard `LIKE '%...'` pattern |
| `LH210` | `CRITICAL` | DML | Reference to an unknown column not present in resolved catalog table |
| `LH211` | `CRITICAL`/`WARNING` | DML | `INSERT` target column missing, count mismatch, or positional type-family mismatch |
| `LH212` | `WARNING` | DML | `INSERT OVERWRITE` on a partitioned table without `PARTITION (...)` |
| `LP001` | `CRITICAL`/`WARNING` | Profile | Instance data skew (`>=3x` time or row skew across instances) |
| `LP002` | `CRITICAL`/`WARNING` | Profile | Dominant execution bottleneck operator (`>=40%` time share or `>=5s`) |
| `LP003` | `WARNING` | Profile | Heavy scan with low filter selectivity (`<20%` on `>=10M` rows) |
| `LP004` | `CRITICAL`/`WARNING` | Profile | Heavy `BROADCAST` join memory/fan-out risk |
| `LP005` | `CRITICAL`/`WARNING` | Profile | High operator peak memory (`>=1.5 GB`) or disk spill |
| `LP006` | `WARNING` | Profile | Heavy network shuffle / exchange traffic (`>=1 GB` or `>=25%` time share) |
| `LP007` | `CRITICAL`/`WARNING` | Profile | Pipeline dependency / runtime filter wait stall (`>=3s` and `>2x` exec time) |
| `LP008` | `CRITICAL`/`WARNING` | Profile | Inverted Hash Join build/probe side (build rows `>= 500K` and `>2x` probe rows) |
| `LP009` | `CRITICAL`/`WARNING` | Profile | Low pre-aggregation reduction ratio (`>= 1M` input rows and `>= 80%` pass-through) |
| `LE001` | `CRITICAL` | Online EXPLAIN | SQL/metadata error reported by Doris/StarRocks FE under read-only `--dsn --explain` |

---

## CI & Agent Extensions

- **GitHub Actions PR Gate**: Copy [`.github/workflows/sql-guard-template.yml`](.github/workflows/sql-guard-template.yml) to upload SARIF findings to GitHub Code Scanning and comment SQL violations on pull requests.
- **Project Config (`.lh-doctor.toml`) & Inline Suppressions**: Run `lh-doctor init` (see [`.lh-doctor.toml.example`](examples/.lh-doctor.toml.example)) to customize ignored rules, severity overrides, `max_buckets`, partition column names, and `exclude` globs; also supports inline SQL suppression comments (`-- lh-doctor: disable=LH203`, `disable-file`, `disable-next-line`, `-- noqa`).
- **Included Agent Skills (`skills/`) & Slash Commands (`.claude/commands/`)**: [`doris-starrocks-modeling`](skills/doris-starrocks-modeling/SKILL.md), [`paimon-flink-lakehouse`](skills/paimon-flink-lakehouse/SKILL.md), [`lakehouse-sql-and-profile-tuning`](skills/lakehouse-sql-and-profile-tuning/SKILL.md), [`lakehouse-lineage-and-dqc`](skills/lakehouse-lineage-and-dqc/SKILL.md), plus `/lh-audit`, `/lh-profile`, and `/lh-impact`.
- **MCP Tools (`lh-doctor mcp`)**: See [`examples/mcp_config.json`](examples/mcp_config.json); exposes `audit_sql`, `inspect_catalog`, `trace_impact`, `analyze_profile`, `compare_profiles`, and `generate_dqc`.

---

## License

[MIT](LICENSE)
