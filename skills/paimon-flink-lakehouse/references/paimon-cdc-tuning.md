# Flink CDC + Paimon Memory & Compaction Tuning

## Whole-Database Sync Anti-OOM Defaults

```sql
CREATE TABLE IF NOT EXISTS ods_orders (
    order_id BIGINT COMMENT 'Order ID',
    user_id BIGINT COMMENT 'User ID',
    pay_amount DECIMAL(18, 2) COMMENT 'Paid amount',
    dt STRING COMMENT 'Partition date yyyy-MM-dd',
    PRIMARY KEY (order_id, dt) NOT ENFORCED
)
COMMENT 'ODS order stream from MySQL CDC'
PARTITIONED BY (dt)
WITH (
    'connector' = 'paimon',
    'bucket' = '8',
    'bucket-key' = 'order_id',
    'changelog-producer' = 'lookup',
    'snapshot.time-retained' = '7 d',
    'compaction.max.file-num' = '50',
    'write-buffer-size' = '256 mb'
);
```

## Checklist for Backpressure / Compaction OOM

- Enable RocksDB incremental checkpointing (`state.backend.incremental: true`).
- If `changelog-producer = 'lookup'` spikes memory, set `'lookup.cache-max-memory-size'` or switch to `'full-compaction'` with checkpoint interval `1min`–`5min`.
- Ensure TaskManager managed memory covers `write-buffer-size * parallelism` per subtask.
