# Lakehouse Doctor 强制门禁演进路线图（Route A）

> **基线版本**：`v1.2.0`（217 项测试通过，20 条内置规则）  
> **演进目标**：在不追求“零集群、全方言、编译器级全量等价”的前提下，用 4 个可独立发版的里程碑，把 `lakehouse-doctor` 从 **静态辅助检查（Advisory）** 演进为 **生产可落地的 Tier-1 CI 强制门禁（Blocking Gate）**。

---

## 1. 背景与定位

### 1.1 为什么“辅助检查”不等于“强制门禁”

强制门禁与辅助提醒面对的是完全不同的工程红线：

1. **误报率必须趋近于 0**：如果门禁频繁卡住合法上线 PR，团队会在短时间内关闭拦截开关或泛滥使用行内抑制。
2. **漏报边界必须透明可控**：不能因为 SQL 使用了多层 CTE、派生表、`UNION ALL`、视图链或宏扩展而静默放行高危操作；当覆盖率或元数据不完整时，必须给出显式、可自动判定的状态信号。
3. **可量化的真实语料证据**：仅靠合成单元测试无法证明在真实业务 SQL 上的解析率与误报率，开源与企业落地都需要可复现的基准测试报告。

### 1.2 纯离线静态工具的客观边界（明确不做项）

以下能力受限于纯静态分析的本质，**不列入** Route A 强制门禁承诺范围：

- **不追求 5 套方言与引擎原生 Parser 的 100% 实时对齐**：`sqlglot` + 预处理无法覆盖所有引擎版本持续新增的复杂语法糖（如异步物化视图完整语法、动态联邦属性、UDF 内部逻辑）。
- **不承诺任意动态模板的完全展开**：复杂 dbt 宏、动态拼接表名或超过分支上限的 Jinja 控制流，只能诚实标记为 `indeterminate`，由门禁策略决定是否阻断或放行。
- **不做依赖集群实时统计信息的性能绝对判定**：在无行数、基数分布与物理计划的前提下，无法仅靠 SQL 文本精准判断某次 `JOIN` 是否必然 OOM；这类判断属于性能建议（Tier-2）或在线 `EXPLAIN` 范畴。

---

## 2. 当前基线（`v1.2.0`）与核心缺口

### 2.1 现有工程基础

`v1.2.0` 已经具备较完整的 CI 门禁外围能力：

- **增量与基线控制**：`audit` 已支持 `--changed-files`、`--since`（保留全仓目录构建上下文）、`--baseline` / `--write-baseline`、`--fail-on`（`critical | warning | none`）与 `--strict-coverage`。
- **标准化交付物**：支持 `text`、`json`、`ai-json`、`sarif`（SARIF 2.1.0，支持 `--sarif-out`）。
- **只读在线增强**：支持 `--dsn` 拉取缺失 DDL 及 `--explain` 只读校验。
- **抑制审计与覆盖率透明度**：支持行内抑制统计（`suppressed_count`、`suppressed_without_reason`）与 `coverage.complete` / `indeterminate_checks` 上报。

### 2.2 现有 20 条审计规则清单（`v1.2.0`）

| 规则 ID | 默认级别 | 标题 | 拟分层方向（供 M1 评审确认） |
| :--- | :--- | :--- | :--- |
| `LH001` | `CRITICAL` | SQL syntax / parse error | Tier-1 候选（主力方言下高确定性解析失败） |
| `LH101` | `WARNING` | Unique Key missing Merge-on-Write | Tier-2 Advisory |
| `LH102` | `WARNING` | Suboptimal bucket count | Tier-2 Advisory |
| `LH103` | `WARNING` | Layered table missing partition definition | Tier-2 Advisory |
| `LH104` | `WARNING` | Incomplete Paimon lakehouse operational properties | Tier-2 Advisory |
| `LH105` | `INFO` | Missing table or column comments | Tier-2 Advisory |
| `LH106` | `WARNING` | Bucket key uses partition or low-cardinality column | Tier-2 Advisory |
| `LH201` | `CRITICAL` | Partition pruning disabled by function wrap | Tier-1 候选（明确有元数据且函数包裹分区列） |
| `LH202` | `CRITICAL` | Missing partition filter on partitioned table | Tier-1 候选（明确识别为分区表且无合法豁免条件） |
| `LH203` | `CRITICAL` | Implicit type cast in JOIN/WHERE comparison | 待 M3 Binder 收口后按确定性再分级 |
| `LH204` | `WARNING` | SELECT * used in query | Tier-2 Advisory |
| `LH205` | `WARNING` | INSERT without explicit target column list | Tier-2 Advisory |
| `LH206` | `CRITICAL` | Unconstrained JOIN / Cartesian product risk | Tier-1 候选（显式 `CROSS JOIN` / 无条件 `JOIN`） |
| `LH207` | `WARNING` | Global ORDER BY without LIMIT | Tier-2 Advisory |
| `LH208` | `WARNING` | Multiple COUNT(DISTINCT ...) in single SELECT | Tier-2 Advisory |
| `LH209` | `INFO` | Leading wildcard in LIKE pattern | Tier-2 Advisory |
| `LH210` | `CRITICAL` | Unknown column reference | 依赖真实快照（M2）+ 统一 Binder（M3）降低误报 |
| `LH211` | `CRITICAL` | INSERT column / type mismatch | Tier-1 候选（仅针对明确列数不匹配或硬类型冲突） |
| `LH212` | `WARNING` | Full-table INSERT OVERWRITE without PARTITION clause | Tier-1/Tier-2 待结合高危写策略确定 |
| `LH213` | `CRITICAL` | Destructive or unfiltered write statement | Tier-1 核心（`TRUNCATE`、`DROP TABLE/VIEW`、无 `WHERE` 的 `DELETE`/`UPDATE`） |

### 2.3 距离“可做强制门禁”的 5 大核心缺口

1. **缺少真实业务 SQL 语料回归基准**：当前 217 项测试均为合成用例，缺乏真实数仓 SQL 上的 Parse 成功率与 Tier-1 误报率量化报告。
2. **规则未按“确定性”拆分为 Tier-1（强阻断）与 Tier-2（提醒）**：高确定性红线与主观规范/启发式规则混跑，容易导致整体不敢开阻断。
3. **缺少统一的语义绑定层（Scope & Type Binder）**：`LH202`、`LH203`、`LH210`、`LH211` 与血缘分析各自遍历 AST 并处理 CTE/派生表/类型推导，存在规则间视角不一致与重复逻辑风险。
4. **缺少“真实元数据快照”一等公民工作流**：只扫 Git 仓库里的 DDL 往往缺历史存量表；CI 中又不希望每次都强依赖直连线上 FE，需要离线可加载的权威快照方案。
5. **缺少门禁级防绕过机制与标准退出码契约**：高危规则（如 `LH213`）尚未禁止行内随手忽略；CLI 尚未严格区分“发现阻断违规”与“覆盖率不全/工具配置错误”。

---

## 3. 演进路线图（4 个里程碑）

### M1（目标版本 `v1.3.0`）：门禁契约与防绕过治理

**目标**：在不大幅改动解析与语义内核的前提下，先把门禁规则边界、豁免权限与 CI 退出码契约立住。

**主要改动范围**：
- **门禁预设 `--preset gate`**（CLI 参数与 `.lh-doctor.toml` `[audit] preset = "gate" | "full"`）：
  - `gate` 预设仅激活 Tier-1 高确定性规则子集（默认全量模式保持兼容）；
  - 明确区分 Tier-1 阻断项与 Tier-2 提醒项（或支持输出提醒但不计入失败退出码）。
- **不可自行豁免规则（`unignorable_rules`）**（`src/lakehouse_doctor/config.py` + `src/lakehouse_doctor/rules/__init__.py`）：
  - 默认或可通过配置将 `LH213` 等高危规则列入 `unignorable_rules`，阻止开发者通过行内 `-- lh-doctor: ignore` 直接绕过；
  - 在报告中显式标出被拒绝的绕过尝试。
- **标准化退出码契约**（`src/lakehouse_doctor/cli.py`）：
  - `0`：审计通过（无达到阈值的阻断项，且若启用 `--strict-coverage` 则覆盖完整）；
  - `1`：发现达到阻断级别的规则违规；
  - `2`：启用 `--strict-coverage` 时出现覆盖不全 / 解析失败 / `indeterminate_checks`；
  - `3`：配置文件错误、非法参数或工具内部运行异常（方便 CI 区分 fail-open 与 fail-closed 策略）。
- **方言成熟度分级声明**（文档与配置校验）：
  - 将 **Doris / StarRocks** 定位为 Gate 目标方言；
  - 将 **Paimon / Flink / Spark** 明确标注为 Advisory / Beta 支持，在文档与输出中避免过度承诺。

---

### M2（目标版本 `v1.4.0`）：真实元数据快照工作流

**目标**：解决“仓库缺存量表 DDL 导致误报或 `incomplete coverage`、线上 FE 又不适合在 CI 中高频直连”的死结。

**主要改动范围**：
- **新增 `lh-doctor snapshot` 子命令**：
  - 支持从真实 FE（`--dsn`）或本地 DDL 仓库导出轻量的 `catalog_snapshot.json`（包含库表名、引擎类型、分区/分桶键、列定义与类型、视图元数据、生成时间戳与来源摘要）。
- **分析命令接入 `--catalog-snapshot`**：
  - `audit`、`lineage`、`impact`、`dqc` 均支持传入 `--catalog-snapshot <path>`（或通过 `.lh-doctor.toml` 指定默认路径）；
  - 加载顺序遵循 **“外部权威快照底座 + 当前仓库/PR 内新建或修改 DDL 覆盖叠加”**，实现毫秒级离线精确审计。
- **快照新鲜度校验与 CI 集成模板**：
  - 支持配置快照最大有效天数（如 `max_snapshot_age_days`），超期时发出告警或在 `--strict-coverage` 下提示刷新；
  - 提供定时任务导出快照 + PR 增量 `--since` 门禁的参考 GitHub Actions / GitLab CI 模板。

---

### M3（目标版本 `v1.5.0`）：统一轻量 Scope & Type Binder

**目标**：消除各条规则各自解析 AST、作用域和类型导致的行为分裂，把常见复杂 SQL 误报压到可控范围。

**主要改动范围**：
- **新增 `src/lakehouse_doctor/binder.py`**：
  - 统一处理跨库上下文（`USE catalog.db` / 默认库表解析）；
  - 统一构建作用域树：多层嵌套 CTE、派生表、视图展开链、`UNION / UNION ALL` 分支列对齐、表别名与列别名遮蔽；
  - 统一基础表达式类型推导：字面量、`CAST`、常见日期/字符串/数值函数、`CASE WHEN`、窗口函数输出列类型。
- **核心规则与血缘迁移复用 Binder**：
  - 逐步将 `LH202`、`LH203`、`LH210`、`LH211` 以及 `lineage.py` 迁移到共享 `Binder` 上下文中；
  - 清理各规则中重复的局部 CTE/派生表回溯补丁，提升可维护性与执行效率。

---

### M4（目标版本 `v1.6.0`）：真实 SQL 语料回归基准与误报压测

**目标**：拿到足以说服团队启用 CI 强制门禁的客观量化数据，并围绕压测暴露的盲区定向收口。

**主要改动范围**：
- **建立真实语料基准目录（如 `benchmarks/corpus/`）**：
  - 收集 500–1000+ 条经脱敏处理的真实 Doris / StarRocks / 数仓 SQL（覆盖开源示例、典型 ETL、dbt 编译产物、历史线上报错与高危事故模式）。
- **自动化评测脚本与指标报告**：
  - 按批次自动运行 `audit`，输出可复现统计：
    1. 主力方言（Doris / StarRocks）语句级 **Parse 成功率**（目标 `≥ 99%`）；
    2. `--preset gate` 下 Tier-1 规则 **误报率**（目标 `< 1%`）；
    3. 核心事故模式（`LH213` 破坏性写入、缺分区过滤、函数破坏裁剪、明显语法错误等）**召回率**（目标 `≥ 95%`）；
    4. 增量 `--since` 场景下的端到端 **执行耗时与缓存命中表现**。
- **误报与语法盲区闭环**：
  - 将评测中发现的高频误报与真实 DDL/DML 语法缺口沉淀为自动化回归用例，并将最终基准数据写入 `README.md` / `README_EN.md`。

---

## 4. 各阶段验收清单

### M1（`v1.3.0`）验收标准
- [ ] 支持 `--preset gate` 与 `.lh-doctor.toml` `[audit] preset` 配置，输出可区分阻断项与提醒项
- [ ] 支持 `unignorable_rules` 配置与默认高危保护，行内抑制无法绕过受保护规则
- [ ] 退出码严格落地 `0 / 1 / 2 / 3` 语义，并补充对应 CLI 集成测试
- [ ] README 与 CLI 帮助中明确标注各引擎的 Gate / Advisory 成熟度等级
- [ ] 全量 `ruff` 与 `pytest` 通过，现有默认用法保持向后兼容（或明确变更说明）

### M2（`v1.4.0`）验收标准
- [ ] 实现 `lh-doctor snapshot` 命令，可输出带版本与时间戳的 `catalog_snapshot.json`
- [ ] `audit` / `lineage` / `impact` / `dqc` 支持 `--catalog-snapshot` 并正确执行“快照底座 + PR DDL 叠加”
- [ ] 具备快照格式校验与过期提示测试，模拟缺失仓库 DDL 场景下 `coverage.complete` 恢复为 `true`
- [ ] 提供至少一套完整的 CI 门禁示例配置（定时更新快照 + PR 增量卡点）

### M3（`v1.5.0`）验收标准
- [ ] `src/lakehouse_doctor/binder.py` 落地，统一提供作用域、列解析与基础表达式类型信息
- [ ] `LH202` / `LH203` / `LH210` / `LH211` 与 `lineage.py` 完成切换并移除重复局部推导逻辑
- [ ] 新增覆盖多层 CTE、`UNION ALL`、视图链、别名遮蔽、跨库 `USE` 的语义回归测试集
- [ ] 性能不低于 `v1.2.0` 基线，无新增误报

### M4（`v1.6.0`）验收标准
- [ ] 建成 500–1000+ 条规模的真实 SQL 基准语料库及一键评测脚本
- [ ] 主力方言 Parse 成功率达到 `≥ 99%`
- [ ] `--preset gate` Tier-1 规则在真实语料上的误报率 `< 1%`
- [ ] 核心高危事故模式召回率 `≥ 95%`
- [ ] 文档公开可复现的基准测试方法与真实统计结果

---

## 5. 开工前待拍板事项（进入 M1 前确认）

1. **主力门禁方言聚焦**：是否将首批 Gate 级支持严格收敛为 **Doris + StarRocks**（Paimon / Flink / Spark 先保留为 Advisory / Beta）？
2. **退出码兼容策略**：从 `v1.3.0` 起将覆盖率不全（原 `--strict-coverage` 退出 `1`）和工具异常正式拆分为退出码 `2` 和 `3`，是否需要保留旧行为开关或直接按 `1.3.0` 契约发布？
3. **GitHub Issue 同步**：后续开始 M1 前，是否要把 M1–M4 拆分成对应的 GitHub Milestone 和 Issues 以便跟踪进度？
