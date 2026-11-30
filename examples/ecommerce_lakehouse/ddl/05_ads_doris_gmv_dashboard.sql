-- ADS Layer: Apache Doris Duplicate Key GMV dashboard table (clean configuration)
CREATE TABLE IF NOT EXISTS ads_gmv_dashboard (
    dt DATE NOT NULL COMMENT 'Report date',
    vip_level INT NOT NULL COMMENT 'VIP tier',
    active_users BIGINT COMMENT 'Distinct paying users',
    total_gmv DECIMAL(18, 2) COMMENT 'Total GMV'
)
DUPLICATE KEY(dt, vip_level)
COMMENT 'ADS executive GMV dashboard by VIP tier'
PARTITION BY RANGE(dt) ()
DISTRIBUTED BY HASH(vip_level) BUCKETS 4
PROPERTIES (
    "replication_num" = "3",
    "dynamic_partition.enable" = "true",
    "dynamic_partition.time_unit" = "DAY",
    "dynamic_partition.start" = "-365",
    "dynamic_partition.end" = "3",
    "dynamic_partition.prefix" = "p"
);
