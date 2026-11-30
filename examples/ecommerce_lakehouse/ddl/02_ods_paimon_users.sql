-- ODS Layer: Apache Paimon user dimension table (clean configuration)
CREATE TABLE IF NOT EXISTS ods_users (
    id BIGINT COMMENT 'Primary user ID',
    user_name VARCHAR(128) COMMENT 'User display name',
    vip_level INT COMMENT 'Membership tier level',
    dt STRING COMMENT 'Snapshot partition date yyyy-MM-dd',
    PRIMARY KEY (id, dt) NOT ENFORCED
)
COMMENT 'ODS user profile snapshot from MySQL CDC'
PARTITIONED BY (dt)
WITH (
    'connector' = 'paimon',
    'bucket' = '4',
    'changelog-producer' = 'lookup',
    'snapshot.time-retained' = '7 d',
    'file.format' = 'parquet'
);
