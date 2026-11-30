-- DWS Layer: Apache Doris Aggregate Key daily user order summary (clean configuration)
CREATE TABLE IF NOT EXISTS dws_user_order_1d (
    dt DATE NOT NULL COMMENT 'Stat partition date',
    user_id BIGINT NOT NULL COMMENT 'Buyer user ID',
    vip_level INT REPLACE_IF_NOT_NULL COMMENT 'Latest VIP tier',
    order_cnt BIGINT SUM DEFAULT "0" COMMENT 'Daily paid order count',
    total_gmv DECIMAL(18, 2) SUM DEFAULT "0.00" COMMENT 'Daily total GMV'
)
AGGREGATE KEY(dt, user_id, vip_level)
COMMENT 'DWS daily user order aggregation'
PARTITION BY RANGE(dt) ()
DISTRIBUTED BY HASH(user_id) BUCKETS AUTO
PROPERTIES (
    "replication_num" = "3",
    "dynamic_partition.enable" = "true",
    "dynamic_partition.time_unit" = "DAY",
    "dynamic_partition.start" = "-180",
    "dynamic_partition.end" = "3",
    "dynamic_partition.prefix" = "p"
);
