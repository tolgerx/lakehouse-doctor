---
name: paimon-flink-lakehouse
description: Design and tune Apache Paimon + Flink CDC lakehouse tables, changelog-producer modes, snapshot expiration, and bucket strategies with lh-doctor verification.
---

# Apache Paimon & Flink CDC Lakehouse Ops

Use this skill when designing Paimon DDLs, configuring Flink CDC ingestion pipelines, or troubleshooting compaction/snapshot growth.

## Core Engineering Rules

1. **Primary-Key Tables (`PRIMARY KEY (...) NOT ENFORCED`)**:
   - Always configure `'changelog-producer'` explicitly:
     - `'input'` when upstream is append/CDC with full before/after images and no partial updates.
     - `'lookup'` for high-throughput Flink CDC upserts requiring low-latency downstream streaming reads.
     - `'full-compaction'` when downstream tolerates checkpoint-interval latency and wants minimal write amplification.
2. **Bound Snapshot Accumulation**:
   - Always set `'snapshot.time-retained'` (e.g. `'7 d'` or `'24 h'`) or `'snapshot.num-retained.max'` so expired snapshots and orphaned data files are cleaned automatically.
3. **Choose Fixed vs Dynamic Buckets Carefully**:
   - Fixed `'bucket' = '4'`..`'32'` with `'bucket-key'` avoids unbounded Flink hash-index state.
   - Only use `'bucket' = '-1'` (dynamic bucket) when partition sizes skew heavily and TaskManager memory is sized for RocksDB index state.
4. **Always Partition Layered ODS/DWD Paimon Tables**:
   - Declare `PARTITIONED BY (dt)` to enable partition-level compaction and time-travel pruning.

## Mandatory Deterministic Verification Loop

After authoring Paimon/Flink DDLs, verify with `lh-doctor`:

```bash
lh-doctor catalog <sql_dir_or_file>
lh-doctor audit <sql_dir_or_file> --dialect paimon --fail-on warning
```

Or via MCP: call `audit_sql` (`dialect="paimon"`). Resolve any `LH103` / `LH104` / `LH105` findings before finalizing. See [paimon-cdc-tuning.md](references/paimon-cdc-tuning.md) for Flink CDC memory tuning.
