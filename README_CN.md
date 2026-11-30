# Lakehouse Doctor (`lh-doctor`)

[English](README.md) | **简体中文**

**面向 Apache Doris、StarRocks、Apache Paimon 与 Flink SQL 的零集群依赖离线 SQL 静态诊断、字段级血缘追踪与数仓治理工具。**

区别于只看单条 SQL 的简单正则检查器，`lakehouse-doctor` 会先扫描整个数仓项目中的 `CREATE TABLE` 建表语句，在内存中构建 **离线 Schema Catalog（元数据目录）**，在此基础上无需连接真实集群即可完成 **Schema-Aware（感知表结构）** 的静态审计与 **跨文件字段级血缘 / 变更影响面分析**。

![Lakehouse Doctor Demo](assets/demo-overview.svg)

---

## 核心能力

1. **离线元数据目录推导 (`catalog`)**
   - 自动解析 Doris（`DUPLICATE` / `UNIQUE` / `AGGREGATE KEY`）、StarRocks（`PRIMARY KEY`）与 Apache Paimon / Flink SQL（`WITH (...)`、`PARTITIONED BY`）建表语句，提取字段类型族、分区键、分桶策略与引擎配置。
2. **Schema-Aware 静态 SQL 审计 (`audit`)**
   - **DDL 建模规范 (`LH101`–`LH106`)**：Doris/SR 主键模型未开启 `Merge-on-Write`、分桶数过大（`>64`）或过小、分层表缺失分区、Paimon 表缺失 `changelog-producer` 或快照保留策略、使用分区/低基数列作为 Hash 分桶键、缺失表/字段注释。
   - **DML 性能陷阱 (`LH201`–`LH209`)**：分区字段套用函数导致分区裁剪失效、查询分区表遗漏分区过滤条件、**跨表 JOIN 隐式类型转换**（真实对照 DDL 比对出 `VARCHAR` vs `BIGINT`）、`SELECT *`、`INSERT` 省略目标列名、笛卡尔积风险、无 `LIMIT` 的全局 `ORDER BY`、多列 `COUNT(DISTINCT)`、前导通配符 `LIKE '%...'`。
   - 支持终端彩色报告、**JSON** 与 **SARIF 2.1.0**（可直接接入 GitHub Code Scanning 与 PR 门禁）。
3. **跨文件字段级血缘与影响面分析 (`lineage`, `impact`)**
   - 穿透多层 CTE、表别名、`SELECT *` 展开、`UNION ALL`、`INSERT`、`CTAS` 与 `CREATE VIEW`，构建 `ODS → DWD → DWS → ADS` 表级与字段级血缘图。
   - 支持导出 **Mermaid** 流程图、**JSON**，以及 **零外部 CDN 的单文件交互式 HTML 血缘浏览器**。
   - 支持表级 / 字段级上下游变更影响面追踪（例如 `ods_orders.pay_amount` 改动会影响下游哪几层表和指标）。
4. **Doris / StarRocks 慢查询 `Query Profile` 剖析器 (`profile`)**
   - 解析 Doris / StarRocks 文本 Profile，自动计算耗时占比与实例间时间/行数倾斜度，定位 **数据倾斜 (`LP001`)**、**瓶颈算子 (`LP002`)**、**低过滤率 Scan (`LP003`)**、**Broadcast Join 内存膨胀 (`LP004`)**、**高内存/落盘 (`LP005`)** 与 **重网络 Shuffle (`LP006`)**。
   - 支持导出终端/单文件 **HTML 火焰树报告** 及面向 AI Agent 调优的 **精简结构化摘要 (`--format ai-json`)**。
5. **Schema + 血缘驱动的 DQC 数据质量校验 SQL 生成器 (`dqc`)**
   - 自动结合表模型主键、非空约束、业务指标字段及血缘上下游关系，一键生成 **分区新鲜度 (`COUNT(*) > 0`)**、**主键唯一性**、**非空校验**、**指标非负校验** 及 **上下游对账 SQL**。

---

## 快速上手

```bash
git clone https://github.com/tolgerx/lakehouse-doctor.git
cd lakehouse-doctor
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

使用仓库内置的 4 层电商湖仓示例（`examples/ecommerce_lakehouse`，混合 Paimon 与 Doris）：

```bash
# 1. 查看自动解析出的离线 Schema Catalog
lh-doctor catalog examples/ecommerce_lakehouse

# 2. 执行 Schema-Aware DDL/DML 静态审计
lh-doctor audit examples/ecommerce_lakehouse

# 3. 追踪字段级下游影响面
lh-doctor impact examples/ecommerce_lakehouse --column ods_orders.pay_amount

# 4. 导出单文件交互式 HTML 血缘图（浏览器直接双击打开）
lh-doctor lineage examples/ecommerce_lakehouse --format html --output lineage.html

# 5. 一键诊断 Doris / StarRocks Query Profile 文本并生成 HTML 火焰树
lh-doctor profile examples/profiles/doris_skewed_broadcast_join.txt
lh-doctor profile examples/profiles/doris_skewed_broadcast_join.txt --format html --output profile.html

# 6. 自动生成表级/全仓 DQC 数据质量校验 SQL
lh-doctor dqc examples/ecommerce_lakehouse --table dwd_order_detail
```

---

## 实测输出示例（`examples/ecommerce_lakehouse`）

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

## CI / PR 自动门禁集成

项目内置了即插即用的 GitHub Actions 门禁模板 [`.github/workflows/sql-guard-template.yml`](.github/workflows/sql-guard-template.yml)，可在数仓 PR 提交时自动生成 SARIF 安全扫描结果并在 PR 评论区贴出违规 SQL 摘要。

---

## AI Coding Agent 接入（Agent Skills + 零依赖 MCP Server）

适配 **Claude Code、Cursor、OpenAI Codex CLI、Antigravity**，让 AI 编程助手在生成或修改数仓 SQL 后强制调用确定性校验引擎闭环，避免凭空编造建表参数或写出全表扫描 SQL。

### 1. 接入开放标准 Agent Skills (`skills/`)

```bash
ln -s "$(pwd)/skills/"* ./.claude/skills/
```

内置 4 套工程化 Skill 与 3 个 Claude Code 斜杠命令（`.claude/commands/`：`/lh-audit`、`/lh-profile`、`/lh-impact`）：
- [`skills/doris-starrocks-modeling`](skills/doris-starrocks-modeling/SKILL.md)：Doris / StarRocks 模型选型、MOW、分桶估算与 `audit` 自动校验闭环
- [`skills/paimon-flink-lakehouse`](skills/paimon-flink-lakehouse/SKILL.md)：Paimon `changelog-producer`、快照清理与 Flink CDC 防 OOM 调优
- [`skills/lakehouse-sql-and-profile-tuning`](skills/lakehouse-sql-and-profile-tuning/SKILL.md)：Schema-Aware SQL 审查与 `--format ai-json` Profile 诊断
- [`skills/lakehouse-lineage-and-dqc`](skills/lakehouse-lineage-and-dqc/SKILL.md)：改表前字段级 `impact` 影响面分析与 DQC 自动生成

### 2. 接入零依赖 MCP Server (`lh-doctor mcp`)

直接复用 [`examples/mcp_config.json`](examples/mcp_config.json) 配置到 Claude / Cursor / Antigravity：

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

暴露 5 个标准 MCP 工具：`audit_sql`、`inspect_catalog`、`trace_impact`、`analyze_profile`、`generate_dqc`。

---

## 演进路线图

- [x] **v0.1.0 (Phase 1)**：离线 DDL Catalog（Doris / StarRocks / Paimon）、15 条 Schema-Aware 审计规则、跨文件字段级血缘与影响分析、单文件 HTML 可视化、SARIF 与 CI 门禁模板
- [x] **v0.2.0 (Phase 2)**：Doris / StarRocks `Query Profile` 文本瓶颈算子与数据倾斜诊断器（`lh-doctor profile`、HTML 火焰树与 AI 摘要 JSON）+ DQC 数据质量校验 SQL 自动生成（`lh-doctor dqc`）
- [x] **v0.3.0 (Phase 3)**：标准化 Agent Skills (`SKILL.md`)、Claude Code 斜杠命令与零依赖 MCP Server（`lh-doctor mcp`），构建 AI 编程助手的确定性校验闭环

---

## 开源协议

[MIT](LICENSE)
