"""Unit tests for all DDL (LH101-LH106) and DML (LH201-LH209) audit rules."""

from __future__ import annotations

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.parser import parse_sql_text
from lakehouse_doctor.rules import run_audit


def _rule_ids(sql: str, extra_ddl: str = "") -> set[str]:
    stmts = parse_sql_text((extra_ddl + "\n" + sql).strip())
    catalog = build_catalog(stmts)
    diags = run_audit(stmts, catalog)
    return {d.rule_id for d in diags}


def test_lh101_unique_key_mow() -> None:
    bad = """
    CREATE TABLE dwd_u (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    UNIQUE KEY(id, dt) COMMENT 't' PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(id) BUCKETS 8 PROPERTIES ("replication_num" = "3");
    """
    good = """
    CREATE TABLE dwd_u (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    UNIQUE KEY(id, dt) COMMENT 't' PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(id) BUCKETS 8 PROPERTIES ("enable_unique_key_merge_on_write" = "true");
    """
    assert "LH101" in _rule_ids(bad)
    assert "LH101" not in _rule_ids(good)


def test_lh102_bucket_sizing() -> None:
    too_many = """
    CREATE TABLE dwd_a (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(id) BUCKETS 128;
    """
    single = """
    CREATE TABLE dwd_b (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(id) BUCKETS 1;
    """
    good_dim = """
    CREATE TABLE dim_c (id BIGINT COMMENT 'id')
    DUPLICATE KEY(id) COMMENT 't'
    DISTRIBUTED BY HASH(id) BUCKETS 1;
    """
    assert "LH102" in _rule_ids(too_many)
    assert "LH102" in _rule_ids(single)
    assert "LH102" not in _rule_ids(good_dim)


def test_lh103_missing_partition() -> None:
    bad = """
    CREATE TABLE dws_no_part (id BIGINT COMMENT 'id')
    DUPLICATE KEY(id) COMMENT 't' DISTRIBUTED BY HASH(id) BUCKETS 4;
    """
    good = """
    CREATE TABLE dws_with_part (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    """
    assert "LH103" in _rule_ids(bad)
    assert "LH103" not in _rule_ids(good)


def test_lh104_paimon_properties() -> None:
    bad = """
    CREATE TABLE ods_p (id BIGINT COMMENT 'id', dt STRING COMMENT 'dt', PRIMARY KEY (id, dt) NOT ENFORCED)
    COMMENT 't' PARTITIONED BY (dt) WITH ('connector' = 'paimon', 'bucket' = '-1');
    """
    good = """
    CREATE TABLE ods_p (id BIGINT COMMENT 'id', dt STRING COMMENT 'dt', PRIMARY KEY (id, dt) NOT ENFORCED)
    COMMENT 't' PARTITIONED BY (dt) WITH (
        'connector' = 'paimon',
        'bucket' = '4',
        'changelog-producer' = 'lookup',
        'snapshot.time-retained' = '7 d'
    );
    """
    assert "LH104" in _rule_ids(bad)
    assert "LH104" not in _rule_ids(good)


def test_lh105_missing_comments() -> None:
    bad = """
    CREATE TABLE dim_nocomment (id BIGINT, name VARCHAR(32))
    DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 2;
    """
    good = """
    CREATE TABLE dim_commented (id BIGINT COMMENT 'pk', name VARCHAR(32) COMMENT 'name')
    DUPLICATE KEY(id) COMMENT 'clean dim' DISTRIBUTED BY HASH(id) BUCKETS 2;
    """
    assert "LH105" in _rule_ids(bad)
    assert "LH105" not in _rule_ids(good)


def test_lh106_skewed_bucket_key() -> None:
    bad = """
    CREATE TABLE dwd_skew (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(dt) BUCKETS 8;
    """
    good = """
    CREATE TABLE dwd_ok (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(id) BUCKETS 8;
    """
    assert "LH106" in _rule_ids(bad)
    assert "LH106" not in _rule_ids(good)


def test_lh201_partition_pruning_disabled_and_clean_range() -> None:
    ddl = """
    CREATE TABLE dwd_t (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    """
    bad = "SELECT id FROM dwd_t WHERE DATE_FORMAT(dt, '%Y-%m') = '2026-11';"
    good = "SELECT id, CAST(dt AS STRING) AS dt_str FROM dwd_t WHERE dt >= '2026-11-01' AND dt < '2026-12-01';"
    assert "LH201" in _rule_ids(bad, ddl)
    assert "LH201" not in _rule_ids(good, ddl)


def test_lh202_missing_partition_filter() -> None:
    ddl = """
    CREATE TABLE dws_t (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    """
    bad = "SELECT id FROM dws_t WHERE id > 10;"
    good = "SELECT id FROM dws_t WHERE dt = '2026-11-30' AND id > 10;"
    assert "LH202" in _rule_ids(bad, ddl)
    assert "LH202" not in _rule_ids(good, ddl)


def test_lh203_schema_aware_implicit_cast() -> None:
    ddl = """
    CREATE TABLE ods_a (user_id VARCHAR(64) COMMENT 'uid', dt DATE COMMENT 'dt')
    DUPLICATE KEY(user_id) COMMENT 'a' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(user_id) BUCKETS 4;
    CREATE TABLE ods_b (id BIGINT COMMENT 'uid', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 'b' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    """
    bad = """
    SELECT a.user_id FROM ods_a a
    JOIN ods_b b ON a.user_id = b.id AND a.dt = b.dt
    WHERE a.dt = '2026-11-30';
    """
    good = """
    SELECT a.user_id FROM ods_a a
    JOIN ods_b b ON CAST(a.user_id AS BIGINT) = b.id AND a.dt = b.dt
    WHERE a.dt = '2026-11-30';
    """
    assert "LH203" in _rule_ids(bad, ddl)
    assert "LH203" not in _rule_ids(good, ddl)


def test_lh204_to_lh209_dml_rules() -> None:
    ddl = """
    CREATE TABLE tgt (a BIGINT COMMENT 'a', b VARCHAR(32) COMMENT 'b')
    DUPLICATE KEY(a) COMMENT 't' DISTRIBUTED BY HASH(a) BUCKETS 2;
    """
    assert "LH204" in _rule_ids("SELECT * FROM tgt;", ddl)
    assert "LH204" not in _rule_ids("SELECT COUNT(*) FROM tgt;", ddl)

    assert "LH205" in _rule_ids("INSERT INTO tgt SELECT a, b FROM tgt;", ddl)
    assert "LH205" not in _rule_ids("INSERT INTO tgt (a, b) SELECT a, b FROM tgt;", ddl)

    assert "LH206" in _rule_ids("SELECT x.a FROM tgt x CROSS JOIN tgt y;", ddl)
    assert "LH206" not in _rule_ids("SELECT x.a FROM tgt x JOIN tgt y ON x.a = y.a;", ddl)

    assert "LH207" in _rule_ids("SELECT a FROM tgt ORDER BY a DESC;", ddl)
    assert "LH207" not in _rule_ids("SELECT a FROM tgt ORDER BY a DESC LIMIT 10;", ddl)

    assert "LH208" in _rule_ids("SELECT COUNT(DISTINCT a), COUNT(DISTINCT b) FROM tgt;", ddl)
    assert "LH208" not in _rule_ids("SELECT COUNT(DISTINCT a) FROM tgt;", ddl)

    assert "LH209" in _rule_ids("SELECT a FROM tgt WHERE b LIKE '%vip';", ddl)
    assert "LH209" not in _rule_ids("SELECT a FROM tgt WHERE b LIKE 'vip%';", ddl)
