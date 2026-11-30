# Lakehouse Doctor (`lh-doctor`)

[![CI](https://github.com/tolgerx/lakehouse-doctor/actions/workflows/ci.yml/badge.svg)](https://github.com/tolgerx/lakehouse-doctor/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**English** | [简体中文](README_CN.md)

**Zero-cluster offline SQL static auditor, cross-file column lineage analyzer, and AI-ready governance CLI for Apache Doris, StarRocks, Apache Paimon, and Flink SQL.**

Unlike regex-only SQL linters, `lakehouse-doctor` first parses your project's `CREATE TABLE` DDLs into an **in-memory Offline Schema Catalog**, then performs genuine **schema-aware** AST diagnostics and **column-level lineage & impact tracing** without connecting to any running database cluster.

![Lakehouse Doctor Demo](assets/demo-overview.svg)

---

## Key Capabilities

1. **Offline Schema Catalog (`catalog`)**
   - Parses Doris (`DUPLICATE` / `UNIQUE` / `AGGREGATE KEY`), StarRocks (`PRIMARY KEY`), and Apache Paimon / Flink SQL (`WITH (...)`, `PARTITIONED BY`) DDLs into a unified catalog of columns, canonical type families, partitions, buckets, and table properties.
2. **Schema-Aware Static SQL Audit (`audit`)**
   - **DDL Rules (`LH101`–`LH106`)**: Unique Key missing Merge-on-Write (`enable_unique_key_merge_on_write`), bucket explosion (`>64`) or single-bucket bottleneck, missing partitions on layered tables, missing Paimon `changelog-producer` / `snapshot.time-retained`, hash-bucket skew on partition/status columns, and missing table/column comments.
   - **DML Rules (`LH201`–`LH209`)**: Partition pruning disabled by function wrap (`DATE_FORMAT(dt, ...)`), missing partition filter on partitioned tables, **cross-table implicit type casts** (`VARCHAR` vs `BIGINT` verified against DDL), `SELECT *`, positional `INSERT`, unconstrained `JOIN`, global `ORDER BY` without `LIMIT`, multiple `COUNT(DISTINCT ...)`, and leading wildcard `LIKE '%...'`.
   - Outputs terminal text, structured **JSON**, or **SARIF 2.1.0** for GitHub Code Scanning & PR gates.
3. **Cross-File Column Lineage & Impact Analysis (`lineage`, `impact`)**
   - Traces `ODS -> DWD -> DWS -> ADS` across CTEs, aliases, `SELECT *` expansion, `UNION ALL`, `INSERT`, `CTAS`, and `CREATE VIEW`.
   - Exports **Mermaid** diagrams, **JSON**, or a **zero-CDN self-contained single-file HTML interactive explorer**.
   - Performs hop-by-hop upstream/downstream **table & column impact analysis** (`--column ods_orders.pay_amount`).
4. **Doris / StarRocks Query Profile Analyzer (`profile`)**
   - Parses multi-fragment execution profiles, builds a terminal & HTML flame-tree comparing `avg` vs `max` operator time, and flags **data skew (`LP001`)**, **dominant bottlenecks (`LP002`)**, **low scan selectivity (`LP003`)**, **broadcast join memory explosion (`LP004`)**, **high memory/spill (`LP005`)**, and **heavy network exchange (`LP006`)**.
   - Exports `--format ai-json` for token-efficient AI agent SQL tuning.
5. **Schema + Lineage DQC SQL Generator (`dqc`)**
   - Automatically generates runnable SQL assertions for **freshness (`COUNT(*) > 0`)**, **PK/Unique key uniqueness**, **NOT NULL checks**, **non-negative metric sanity**, and **upstream-downstream lineage reconciliation**.

---

## Quick Start

```bash
git clone https://github.com/tolgerx/lakehouse-doctor.git
cd lakehouse-doctor
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

Run against the included 4-layer Paimon + Doris demo (`examples/ecommerce_lakehouse`):

```bash
# 1. Inspect the inferred offline schema catalog
lh-doctor catalog examples/ecommerce_lakehouse

# 2. Run schema-aware DDL & DML audit checks
lh-doctor audit examples/ecommerce_lakehouse

# 3. Trace downstream column-level impact
lh-doctor impact examples/ecommerce_lakehouse --column ods_orders.pay_amount

# 4. Export an interactive single-file HTML lineage explorer
lh-doctor lineage examples/ecommerce_lakehouse --format html --output lineage.html

# 5. Diagnose a Doris/StarRocks Query Profile & export HTML flame-tree
lh-doctor profile examples/profiles/doris_skewed_broadcast_join.txt
lh-doctor profile examples/profiles/doris_skewed_broadcast_join.txt --format html --output profile.html

# 6. Generate DQC SQL assertions from DDL + lineage
lh-doctor dqc examples/ecommerce_lakehouse --table dwd_order_detail
```

---

## Verified Output (`examples/ecommerce_lakehouse`)

### `lh-doctor audit examples/ecommerce_lakehouse`

```text
Lakehouse Doctor Audit  (files: 8, catalog tables: 5)
Summary: 3 CRITICAL | 7 WARNING | 1 INFO

[CRITICAL] LH203 dml/01_dwd_load_order_detail.sql:17 - Implicit type cast in JOIN/WHERE comparison
  SQL:  ON o.user_id = u.id
  Why:  Implicit cast in `o.user_id = u.id`: `ods_orders.user_id` (VARCHAR(64)) vs `ods_users.id` (BIGINT).
  Fix:  Align column types in DDL or explicitly `CAST(o.user_id AS BIGINT)` before joining.

[CRITICAL] LH201 dml/01_dwd_load_order_detail.sql:19 - Partition pruning disabled by function wrap
  SQL:  WHERE DATE_FORMAT(o.dt, '%Y-%m') = '2026-11'
  Why:  Partition column `o.dt` is wrapped in `TIME_TO_STR(CAST(o.dt AS TIMESTAMP), '%Y-%m')`, disabling partition pruning.
  Fix:  Rewrite using a half-open range predicate directly on `o.dt` (e.g. `o.dt >= '2026-11-01' AND o.dt < '2026-12-01'`).

[CRITICAL] LH202 dml/03_ads_gmv_report.sql:8 - Missing partition filter on partitioned table
  SQL:  SELECT * FROM dws_user_order_1d
  Why:  Partitioned table `dws_user_order_1d` (partitioned by `dt`) is scanned without a partition predicate.
  Fix:  Add a filter on `dt` in `WHERE` (or `JOIN ... ON` for outer-joined tables).
...
```

### `lh-doctor impact examples/ecommerce_lakehouse --column ods_orders.pay_amount`

```text
Impact Analysis (downstream): ods_orders.pay_amount -> 3 affected target(s)

  [Hop 1 | DWD] dwd_order_detail.pay_amount
    Path: ods_orders.pay_amount -> dwd_order_detail.pay_amount
  [Hop 2 | DWS] dws_user_order_1d.total_gmv
    Path: ods_orders.pay_amount -> dwd_order_detail.pay_amount -> dws_user_order_1d.total_gmv
  [Hop 3 | ADS] ads_gmv_dashboard.total_gmv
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
[WARNING] LP003 Fragment 2 / OLAP_SCAN_OPERATOR (id=2) - Heavy scan with low filter selectivity
  Why: Scan on `dwd_order_detail` read 180.0M rows with 6.67% selectivity.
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

## Audit Rules Reference

| Rule ID | Severity | Scope | Description |
| :--- | :--- | :--- | :--- |
| `LH101` | `WARNING` | DDL (Doris/SR) | `UNIQUE KEY` table missing `enable_unique_key_merge_on_write = "true"` |
| `LH102` | `WARNING` | DDL (Doris/SR) | `BUCKETS > 64` (tablet proliferation) or `BUCKETS 1` on non-`dim_` table |
| `LH103` | `WARNING` | DDL | Layered table (`ods_`/`dwd_`/`dws_`/`ads_`) missing partition clause |
| `LH104` | `WARNING` | DDL (Paimon) | Missing `changelog-producer` or `snapshot.time-retained` / `snapshot.num-retained.max` |
| `LH105` | `INFO` | DDL | Missing table `COMMENT` or >50% columns missing `COMMENT` |
| `LH106` | `WARNING` | DDL (Doris/SR) | `DISTRIBUTED BY HASH(...)` uses solely partition/date/low-cardinality columns |
| `LH201` | `CRITICAL` | DML | Partition column wrapped in function/arithmetic inside `WHERE` or `JOIN ON` |
| `LH202` | `CRITICAL` | DML | Partitioned catalog table scanned without any partition filter |
| `LH203` | `CRITICAL` | DML | Schema-aware implicit type cast across incompatible column families in `JOIN`/`WHERE` |
| `LH204` | `WARNING` | DML | `SELECT *` used in ETL query (excludes `COUNT(*)`) |
| `LH205` | `WARNING` | DML | `INSERT INTO` / `INSERT OVERWRITE` omits explicit target column list |
| `LH206` | `CRITICAL` | DML | Unconstrained `CROSS JOIN`, missing `ON`/`USING`, or trivial `ON 1 = 1` |
| `LH207` | `WARNING` | DML | Top-level `ORDER BY` without `LIMIT` |
| `LH208` | `WARNING` | DML | Multiple `COUNT(DISTINCT ...)` aggregations in a single `SELECT` |
| `LH209` | `INFO` | DML | Leading wildcard `LIKE '%...'` pattern |
| `LP001` | `CRITICAL`/`WARNING` | Profile | Severe instance data skew (`>=3x` time or row skew across instances) |
| `LP002` | `CRITICAL`/`WARNING` | Profile | Dominant execution bottleneck operator (`>=40%` time share or `>=5s`) |
| `LP003` | `WARNING` | Profile | Heavy scan with low filter selectivity (`<20%` on `>=10M` rows) |
| `LP004` | `CRITICAL`/`WARNING` | Profile | Heavy `BROADCAST` join memory/fan-out risk |
| `LP005` | `CRITICAL`/`WARNING` | Profile | High operator peak memory (`>=1.5 GB`) or disk spill |
| `LP006` | `WARNING` | Profile | Heavy network shuffle / exchange traffic (`>=1 GB` or `>=25%` time share) |

---

## CI / GitHub PR Gate Integration

A ready-to-use GitHub Actions workflow template is provided at [`.github/workflows/sql-guard-template.yml`](.github/workflows/sql-guard-template.yml). It runs `lh-doctor audit --format sarif` for GitHub Code Scanning and posts a diagnostic summary comment on Pull Requests.

---

## AI Coding Agent Integration (Agent Skills + MCP Server)

Turn coding agents (**Claude Code, Cursor, OpenAI Codex CLI, Antigravity**) into deterministic data engineering assistants that validate every generated DDL/DML against your project catalog instead of hallucinating invalid table models or unpartitioned scans.

### 1. Install Open-Standard Agent Skills (`skills/`)

```bash
# Symlink or copy into your project's skills directory
ln -s "$(pwd)/skills/"* ./.claude/skills/
```

Included skills & slash commands:
- [`skills/doris-starrocks-modeling`](skills/doris-starrocks-modeling/SKILL.md) — Table model selection, MOW, bucket sizing, and `lh-doctor audit` loop
- [`skills/paimon-flink-lakehouse`](skills/paimon-flink-lakehouse/SKILL.md) — Paimon `changelog-producer`, snapshot retention, and Flink CDC OOM prevention
- [`skills/lakehouse-sql-and-profile-tuning`](skills/lakehouse-sql-and-profile-tuning/SKILL.md) — Schema-aware ETL review and `--format ai-json` Query Profile triage
- [`skills/lakehouse-lineage-and-dqc`](skills/lakehouse-lineage-and-dqc/SKILL.md) — Pre-change `impact` checks and `dqc` assertion generation
- Claude Code slash commands in [`.claude/commands/`](.claude/commands/): `/lh-audit`, `/lh-profile`, `/lh-impact`

### 2. Connect the Zero-Dependency MCP Server (`lh-doctor mcp`)

Copy [`examples/mcp_config.json`](examples/mcp_config.json) into your MCP client config:

```json
{
  "mcpServers": {
    "lakehouse-doctor": {
      "command": "lh-doctor",
      "args": ["mcp"]
    }
  }
}
```

Exposed MCP tools: `audit_sql`, `inspect_catalog`, `trace_impact`, `analyze_profile`, `generate_dqc`.

---

## Roadmap

- [x] **v0.1.0 (Phase 1)**: Offline DDL Catalog (Doris / StarRocks / Paimon), 15 schema-aware DDL/DML rules, cross-file column lineage & impact analysis, single-file HTML explorer, SARIF & CI templates
- [x] **v0.2.0 (Phase 2)**: Doris / StarRocks `Query Profile` text bottleneck & data-skew analyzer (`lh-doctor profile`, HTML flame-tree & AI summary JSON) + DQC assertion SQL generator (`lh-doctor dqc`)
- [x] **v0.3.0 (Phase 3)**: Open-standard `SKILL.md` suite, Claude Code slash commands & zero-dependency MCP Server (`lh-doctor mcp`) for deterministic AI coding agent verification loops

---

## License

[MIT](LICENSE)
