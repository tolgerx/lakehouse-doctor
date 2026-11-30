-- DWD Layer: Apache Doris Unique Key order detail table
-- Intentional issues: missing Merge-on-Write (LH101), BUCKETS 128 too large (LH102), bucketed by partition key dt (LH106)
CREATE TABLE IF NOT EXISTS dwd_order_detail (
    order_id BIGINT NOT NULL COMMENT 'Order primary key',
    dt DATE NOT NULL COMMENT 'Order partition date',
    user_id BIGINT NOT NULL COMMENT 'Buyer user ID',
    user_name VARCHAR(128) COMMENT 'Buyer display name',
    vip_level INT COMMENT 'Buyer VIP tier',
    pay_amount DECIMAL(18, 2) COMMENT 'Paid amount in CNY',
    order_status VARCHAR(32) COMMENT 'Order status'
)
UNIQUE KEY(order_id, dt)
COMMENT 'DWD enriched order detail'
PARTITION BY RANGE(dt) ()
DISTRIBUTED BY HASH(dt) BUCKETS 128
PROPERTIES (
    "replication_num" = "3",
    "dynamic_partition.enable" = "true",
    "dynamic_partition.time_unit" = "DAY",
    "dynamic_partition.start" = "-90",
    "dynamic_partition.end" = "3",
    "dynamic_partition.prefix" = "p",
    "dynamic_partition.buckets" = "128"
);
