# Doris & StarRocks DDL Engineering Checklist

## 1. Bucket Sizing Formula

$$\text{Buckets} \approx \max\left(4,\ \left\lceil \frac{\text{Single Partition Uncompressed Size} \times 0.35}{300\text{ MB}} \right\rceil\right)$$

- Prefer `BUCKETS AUTO` on Doris 2.x+ when partition volumes vary significantly.
- Avoid `BUCKETS > 64` per partition unless a single partition exceeds ~30 GB compressed.
- Avoid `BUCKETS 1` on fact/summary tables (causes single-tablet scan bottleneck).

## 2. Recommended Doris Unique Key (MOW) Template

```sql
CREATE TABLE IF NOT EXISTS dwd_order_detail (
    order_id BIGINT NOT NULL COMMENT 'Order primary key',
    dt DATE NOT NULL COMMENT 'Order partition date',
    user_id BIGINT NOT NULL COMMENT 'Buyer user ID',
    pay_amount DECIMAL(18, 2) COMMENT 'Paid amount',
    INDEX idx_user_id (user_id) USING INVERTED COMMENT 'Inverted index for user filter'
)
UNIQUE KEY(order_id, dt)
COMMENT 'DWD enriched order detail'
PARTITION BY RANGE(dt) ()
DISTRIBUTED BY HASH(order_id) BUCKETS AUTO
PROPERTIES (
    "replication_num" = "3",
    "enable_unique_key_merge_on_write" = "true",
    "dynamic_partition.enable" = "true",
    "dynamic_partition.time_unit" = "DAY",
    "dynamic_partition.start" = "-90",
    "dynamic_partition.end" = "3",
    "dynamic_partition.prefix" = "p"
);
```
