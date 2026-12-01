"""Tests for offline DDL catalog builder across Doris, StarRocks, and Paimon."""

from __future__ import annotations

from pathlib import Path

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.parser import parse_sql_files, parse_sql_text


def test_parse_doris_unique_aggregate_duplicate_ddls() -> None:
    sql = """
    CREATE TABLE dw.dwd_orders (
        order_id BIGINT NOT NULL COMMENT 'Order ID',
        dt DATE NOT NULL COMMENT 'Order date',
        pay_amount DECIMAL(18, 2) COMMENT 'Pay amount'
    )
    UNIQUE KEY(order_id, dt)
    COMMENT 'Order detail table'
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(order_id) BUCKETS 16
    PROPERTIES (
        "replication_num" = "3",
        "enable_unique_key_merge_on_write" = "true"
    );

    CREATE TABLE dws_sales (
        dt DATE,
        shop_id BIGINT,
        gmv DECIMAL(18, 2) SUM DEFAULT "0"
    )
    AGGREGATE KEY(dt, shop_id)
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(shop_id) BUCKETS AUTO;
    """
    catalog = build_catalog(parse_sql_text(sql))

    dwd = catalog.get("dw.dwd_orders")
    assert dwd is not None
    assert dwd.engine == "doris"
    assert dwd.table_model == "UNIQUE"
    assert dwd.partition_columns == ["dt"]
    assert dwd.bucket_columns == ["order_id"]
    assert dwd.bucket_count == 16
    assert dwd.properties["enable_unique_key_merge_on_write"] == "true"
    assert dwd.comment == "Order detail table"
    assert dwd.get_column("pay_amount").normalized_type == "DECIMAL"
    assert catalog.get("dwd_orders") is dwd

    dws = catalog.get("dws_sales")
    assert dws is not None
    assert dws.table_model == "AGGREGATE"
    assert dws.bucket_count == "AUTO"


def test_parse_starrocks_primary_key_ddl() -> None:
    sql = """
    CREATE TABLE sr_orders (
        order_id BIGINT NOT NULL,
        dt DATE NOT NULL,
        amount DECIMAL(12, 2)
    )
    PRIMARY KEY(order_id, dt)
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(order_id) BUCKETS 8;
    """
    catalog = build_catalog(parse_sql_text(sql, dialect="starrocks"))
    tbl = catalog.get("sr_orders")
    assert tbl is not None
    assert tbl.engine == "starrocks"
    assert tbl.table_model == "PRIMARY"
    assert tbl.bucket_count == 8


def test_parse_paimon_flink_ddl() -> None:
    sql = """
    CREATE TABLE ods_events (
        event_id STRING,
        user_id BIGINT,
        ts TIMESTAMP(3),
        dt STRING,
        PRIMARY KEY (event_id, dt) NOT ENFORCED
    )
    COMMENT 'Paimon event stream'
    PARTITIONED BY (dt)
    WITH (
        'connector' = 'paimon',
        'bucket' = '8',
        'bucket-key' = 'user_id',
        'changelog-producer' = 'lookup',
        'snapshot.time-retained' = '7 d'
    );
    """
    catalog = build_catalog(parse_sql_text(sql))
    tbl = catalog.get("ods_events")
    assert tbl is not None
    assert tbl.engine == "paimon"
    assert tbl.table_model == "PRIMARY"
    assert tbl.partition_columns == ["dt"]
    assert tbl.bucket_columns == ["user_id"]
    assert tbl.bucket_count == 8
    assert tbl.get_column("event_id").normalized_type == "STRING"
    assert tbl.get_column("user_id").normalized_type == "INT"
    assert tbl.get_column("ts").normalized_type == "TIMESTAMP"


def test_example_ecommerce_catalog() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    stmts = parse_sql_files(repo_root / "examples" / "ecommerce_lakehouse")
    catalog = build_catalog(stmts)
    assert len(catalog.tables) == 5
    assert catalog.get("ods_orders").get_column("user_id").normalized_type == "STRING"
    assert catalog.get("ods_users").get_column("id").normalized_type == "INT"


def test_table_comment_in_any_legal_doris_clause_order() -> None:
    sql = """
    CREATE TABLE IF NOT EXISTS ods_style_a (
        id BIGINT NOT NULL COMMENT "ID",
        dt DATE NOT NULL COMMENT "分区"
    ) COMMENT "写法A"
    ENGINE=OLAP
    DUPLICATE KEY(id, dt)
    PARTITION BY RANGE(dt) (PARTITION p202611 VALUES [("2026-11-01"), ("2026-12-01")])
    DISTRIBUTED BY HASH(id) BUCKETS 10;

    CREATE TABLE IF NOT EXISTS ods_style_b (
        id BIGINT NOT NULL COMMENT "ID",
        dt DATE NOT NULL COMMENT "分区"
    ) ENGINE=OLAP
    DUPLICATE KEY(id, dt)
    COMMENT "写法B"
    PARTITION BY RANGE(dt) (PARTITION p202611 VALUES [("2026-11-01"), ("2026-12-01")])
    DISTRIBUTED BY HASH(id) BUCKETS 10;

    CREATE TABLE IF NOT EXISTS ods_style_c (
        id BIGINT NOT NULL COMMENT "ID",
        dt DATE NOT NULL COMMENT "分区"
    ) ENGINE=OLAP
    COMMENT "写法C"
    DUPLICATE KEY(id, dt)
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(id) BUCKETS 10;
    """
    catalog = build_catalog(parse_sql_text(sql))
    assert catalog.get("ods_style_a").comment == "写法A"
    assert catalog.get("ods_style_b").comment == "写法B"
    assert catalog.get("ods_style_c").comment == "写法C"
