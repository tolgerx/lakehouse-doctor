-- ODS Layer: Apache Paimon order stream via Flink CDC
-- Intentional issues: missing changelog-producer & snapshot.time-retained (LH104), missing table/column comments (LH105)
CREATE TABLE IF NOT EXISTS ods_orders (
    order_id BIGINT,
    user_id VARCHAR(64),
    pay_amount DECIMAL(18, 2),
    order_status VARCHAR(32),
    created_at TIMESTAMP(3),
    dt STRING,
    PRIMARY KEY (order_id, dt) NOT ENFORCED
)
PARTITIONED BY (dt)
WITH (
    'connector' = 'paimon',
    'bucket' = '-1',
    'file.format' = 'parquet'
);
