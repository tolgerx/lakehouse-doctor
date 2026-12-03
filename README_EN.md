# Lakehouse Doctor (`lh-doctor`)

[![CI](https://github.com/tolgerx/lakehouse-doctor/actions/workflows/ci.yml/badge.svg)](https://github.com/tolgerx/lakehouse-doctor/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/lakehouse-doctor.svg)](https://pypi.org/project/lakehouse-doctor/)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[简体中文](README.md) | **English**

**Offline lakehouse diagnostics (CLI + stdio MCP + Agent Skills) for Apache Doris & StarRocks, with Paimon DDL checks.**

Lets both engineers and AI Coding Agents (Cursor / Claude Code / Codex) run schema-aware SQL audits, column impact analysis, and token-budgeted Query Profile triage **without live cluster credentials** — whether SQL lives in Git PRs or web schedulers.

![Lakehouse Doctor Demo](assets/demo-overview.svg)

---

## Core Capabilities

1. **Agent-Native Read-Only Evidence Interface (`mcp` + `skills/` + `ai-json`)**
   - Launch a dependency-light stdio MCP server in one command (`uvx lakehouse-doctor mcp`). It exposes `audit_sql`, `inspect_catalog`, `trace_impact`, `analyze_profile`, `compare_profiles`, and the `rules/catalog` resource, with tool `annotations`, `-32700` malformed-frame resilience, and a resident project cache. Tool results use `structuredContent` with protocol `2025-06-18` and text JSON with earlier versions.
   - Budgeted `--format ai-json` compaction keeps 50k-line profiles within strict character limits; paired with 4 domain [`skills/`](skills) and [`.claude/commands/`](.claude/commands) for a "verify -> edit -> re-check" workflow.
   - **Anti-hallucination `coverage` contract**: missing/ambiguous tables, fallback parsing, dynamic template predicates, and dropped Jinja `{% elif / else %}` branches explicitly mark `coverage.complete = false` so Agents never confuse partial scans with a clean pass.
2. **Offline Query Profile Triage & Honest Diffs (`profile`)**
   - Zero setup friction (no Git, no DDL files, no cluster credentials): parse exported Doris (2.x–4.x) or StarRocks 3.x profiles to flag skew (`LP001`), bottleneck operators (`LP002`), low-selectivity scans (`LP003`), broadcast bloat (`LP004`), memory/spill (`LP005`, `HashTableMemoryUsage`), and stalls (`LP007`), while suppressing misleading speedups on non-comparable `--diff` runs.
3. **Schema-Aware Static SQL Audit & Column Impact (`audit` / `catalog` / `impact` / `lineage`)**
   - Builds an offline catalog from `CREATE TABLE`, CTAS, `ALTER TABLE`, and `USE CATALOG / USE db` (plus selective read-only `--dsn` FE backfill when DDLs are absent from Git) to catch implicit casts (`LH203`), broken partition pruning (`LH201`), missing partition filters (`LH202`), `SELECT *` overflows / multi-branch `UNION ALL` mismatches (`LH211`), unknown columns (`LH210`), and column lineage impact.

### Scope & Limitations

- **Intended role**: Built as a **local self-check tool, read-only Agent evidence server, Profile triager, and PR advisory reviewer (`--fail-on none`)** — not a blind blocking gate; instruct Agents never to insert `-- lh-doctor: disable` just to force a green status.
- **Metadata source**: When DDLs reside in FE rather than Git, pass a read-only test FE `--dsn` for selective table backfill.
- **Flink SQL / Paimon**: Uses Spark/Hive dialect fallbacks + syntax normalization for structural/column checks, not native Flink planner, watermark, or state validation.
- **Incremental auditing & strict coverage gate**. DDL changes trigger re-audits across multiple downstream hops. `--since` also tracks deleted DDL in Git. Use `--baseline` to filter accepted findings and `--strict-coverage` to fail on incomplete coverage.

---

## Quick Start

### Option 1: Connect to Coding Agents (MCP + Skills)

Register `lh-doctor mcp` in your MCP-compatible coding agent (see [`examples/mcp_config.json`](examples/mcp_config.json)):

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

### Option 2: CLI Workflows

```bash
pip install lakehouse-doctor
# Optional: enable read-only FE schema backfill & EXPLAIN (--dsn / --explain)
pip install "lakehouse-doctor[online]"
```

```bash
# 1. Zero-config Profile triage & token-budgeted summary
lh-doctor profile slow_profile.txt
lh-doctor profile slow_profile.txt --format ai-json
lh-doctor profile before.txt --diff after.txt

# 2. Local self-check on a SQL file or directory
lh-doctor audit ./sql --fail-on none

# 3. Baseline legacy repos, then audit PR changes + DDL downstream impact with SARIF export
lh-doctor audit ./sql --write-baseline .lh-baseline.json
lh-doctor audit ./sql --since origin/main --baseline .lh-baseline.json --format json --sarif-out lh-audit.sarif
```

Audits using a v1 baseline show all findings. Run `--write-baseline` against the previously accepted SQL revision to generate a v2 baseline.

Try the included 4-layer Paimon + Doris demo and sample profiles:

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

## Example Outputs

### `lh-doctor audit examples/ecommerce_lakehouse`

```text
Lakehouse Doctor Audit  (files: 8, catalog tables: 5)
Summary: 3 CRITICAL | 9 WARNING | 1 INFO
Coverage: clean=8, normalized=0, parse_errors=0, missing_tables=0, ambiguous=0, suppressed=0, indeterminate=0
Health Score: 8/100 (Grade F) - heuristic summary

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
| `LH001` | `CRITICAL` | Syntax | SQL syntax error or unrecognized statement keyword |
| `LH101` | `WARNING` | DDL (Doris/SR) | `UNIQUE KEY` table missing `enable_unique_key_merge_on_write = "true"` |
| `LH102` | `WARNING` | DDL (Doris/SR) | `BUCKETS > 64` (tablet proliferation) or `BUCKETS 1` on non-`dim_` table |
| `LH103` | `WARNING` | DDL | Layered table (`ods_`/`dwd_`/`dws_`/`ads_`) missing partition clause |
| `LH104` | `WARNING` | DDL (Paimon) | Missing `changelog-producer` or `snapshot.time-retained` / `snapshot.num-retained.max` |
| `LH105` | `INFO` | DDL | Missing table `COMMENT` or >50% columns missing `COMMENT` |
| `LH106` | `WARNING` | DDL (Doris/SR) | `DISTRIBUTED BY HASH(...)` uses solely partition/date/low-cardinality columns |
| `LH201` | `CRITICAL` | DML | Partition column wrapped in function/arithmetic inside `WHERE` or `JOIN ON` |
| `LH202` | `CRITICAL` | DML | Partitioned catalog table scanned without any partition filter |
| `LH203` | `CRITICAL` | DML | Incompatible column or literal types in `JOIN`/`WHERE` comparisons |
| `LH204` | `WARNING` | DML | `SELECT *` used in ETL query (excludes `COUNT(*)`) |
| `LH205` | `WARNING` | DML | `INSERT INTO` / `INSERT OVERWRITE` omits explicit target column list |
| `LH206` | `CRITICAL` | DML | Unconstrained `CROSS JOIN`, missing `ON`/`USING`, or trivial `ON 1 = 1` |
| `LH207` | `WARNING` | DML | Top-level `ORDER BY` without `LIMIT` |
| `LH208` | `WARNING` | DML | Multiple `COUNT(DISTINCT ...)` aggregations in a single `SELECT` |
| `LH209` | `INFO` | DML | Leading wildcard `LIKE '%...'` pattern |
| `LH210` | `CRITICAL` | DML | Reference to an unknown column not present in resolved catalog table |
| `LH211` | `CRITICAL`/`WARNING` | DML | Missing `INSERT` target column, `SELECT` or `UNION` column count mismatch, positional type mismatch, or potential numeric precision loss |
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

Online `EXPLAIN` uses the catalog and database context of each statement. Unrendered templates and unbound parameters are reported as skips. JSON reports include plans and skip reasons in `coverage.online_explain`.

---

## Optional Extensions & CI

- **GitHub PR Advisory Workflow**: Copy [`.github/workflows/sql-guard-template.yml`](.github/workflows/sql-guard-template.yml) to upload SARIF findings and update PR comments in place.
- **Project Config & Inline Suppressions**: Run `lh-doctor init` to create `.lh-doctor.toml` (see [`.lh-doctor.toml.example`](examples/.lh-doctor.toml.example)); suppress individual lines with `-- lh-doctor: disable=LH203 -- reason: ...` or `-- noqa`.
- **Read-only stdio MCP Server (Optional)**: Register `lh-doctor mcp` (or `uvx lakehouse-doctor mcp`, see [`examples/mcp_config.json`](examples/mcp_config.json)) as a read-only evidence tool for coding agents, paired with [`skills/`](skills) and [`.claude/commands/`](.claude/commands).
- **Starter DQC SQL Templates (Optional)**. `lh-doctor dqc <path> --table <table>` generates SQL assertions from discovered schemas. Row-count reconciliation requires a full overwrite from a single source with matching key grain and partition mapping.

---

## License

[MIT](LICENSE)
