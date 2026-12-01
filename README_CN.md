# Lakehouse Doctor (`lh-doctor`)

[![CI](https://github.com/tolgerx/lakehouse-doctor/actions/workflows/ci.yml/badge.svg)](https://github.com/tolgerx/lakehouse-doctor/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[English](README.md) | **简体中文**

**面向 Apache Doris、StarRocks、Apache Paimon 与 Flink SQL 的离线 SQL 静态审计、字段级血缘分析、Query Profile 诊断、DQC 生成工具与 MCP 服务。**

`lakehouse-doctor` 无需连接真实数据库集群，通过解析项目中的 `CREATE TABLE` 建表语句构建内存元数据目录（Catalog），在此基础上执行 Schema-Aware AST 静态检查、跨文件字段血缘影响面追踪与执行计划剖析。

![Lakehouse Doctor Demo](assets/demo-overview.svg)

---

## 核心功能

- **`catalog`**：解析 Doris、StarRocks、Paimon 及 Flink SQL 建表语句，提取字段类型族、主键/分桶/分区键与引擎属性；支持通过 `--dsn` 只读拉取线上 FE 缺失的 DDL 补全目录。
- **`audit`**：兼容调度宏变量（`${biz_date}`、`#{dt}`、`{{ ds }}`、`{{ ref(...) }}`），运行 15 条 DDL（`LH101`–`LH106`）与 DML（`LH201`–`LH209`）审计规则，支持文本、JSON 与 SARIF 2.1.0 输出。
- **`lineage` / `impact`**：穿透 CTE、`SELECT *` 与 `UNION ALL` 构建 `ODS → DWD → DWS → ADS` 表级与字段级血缘，支持上下游变更影响分析，并导出 Mermaid、JSON 或单文件交互式 HTML。
- **`profile`**：解析 Doris（含 PipelineX `MergedProfile`）与 StarRocks 3.x 慢查询 `Query Profile`（`LP001`–`LP007`），定位实例倾斜、算子等待阻塞、低效 Scan 与 Broadcast 内存膨胀，支持终端火焰图、`--format ai-json` 与单文件 HTML 报告。
- **`dqc`**：结合主键约束与血缘依赖，一键生成新鲜度、主键唯一性、非空、非负指标及上下游行数对账 SQL。
- **`mcp` & `skills/`**：内置标准库 stdio MCP Server（`lh-doctor mcp`）与开放标准 Agent Skills。

---

## 快速上手

```bash
git clone https://github.com/tolgerx/lakehouse-doctor.git
cd lakehouse-doctor
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
# 可选：启用只读 FE 建表补全（--dsn）
pip install -e ".[online]"
```

运行内置的 4 层 Paimon + Doris 示例项目（`examples/ecommerce_lakehouse`）与示例 Profile（`examples/profiles`）：

```bash
lh-doctor catalog examples/ecommerce_lakehouse
lh-doctor audit examples/ecommerce_lakehouse
lh-doctor impact examples/ecommerce_lakehouse --column ods_orders.pay_amount
lh-doctor lineage examples/ecommerce_lakehouse --format html --output lineage.html
lh-doctor profile examples/profiles/doris_skewed_broadcast_join.txt
lh-doctor dqc examples/ecommerce_lakehouse --table dwd_order_detail
```

---

## 输出示例

### `lh-doctor audit examples/ecommerce_lakehouse`

```text
Lakehouse Doctor Audit  (files: 8, catalog tables: 5)
Summary: 3 CRITICAL | 7 WARNING | 1 INFO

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

## CI 与 AI 编程助手集成

- **GitHub PR 自动门禁**：复制 [`.github/workflows/sql-guard-template.yml`](.github/workflows/sql-guard-template.yml) 即可在 PR 中上传 SARIF 扫描结果并自动评论违规 SQL。
- **Agent Skills (`skills/`) 与斜杠命令 (`.claude/commands/`)**：
  ```bash
  ln -s "$(pwd)/skills/"* ./.claude/skills/
  ```
  包含 [`doris-starrocks-modeling`](skills/doris-starrocks-modeling/SKILL.md)、[`paimon-flink-lakehouse`](skills/paimon-flink-lakehouse/SKILL.md)、[`lakehouse-sql-and-profile-tuning`](skills/lakehouse-sql-and-profile-tuning/SKILL.md)、[`lakehouse-lineage-and-dqc`](skills/lakehouse-lineage-and-dqc/SKILL.md) 以及 `/lh-audit`、`/lh-profile`、`/lh-impact`。
- **MCP Server (`lh-doctor mcp`)**：将 [`examples/mcp_config.json`](examples/mcp_config.json) 添加到 Claude Code、Cursor、Codex CLI 等支持 MCP 的客户端，即可调用 `audit_sql`、`inspect_catalog`、`trace_impact`、`analyze_profile`、`generate_dqc`。

---

## 开源协议

[MIT](LICENSE)
