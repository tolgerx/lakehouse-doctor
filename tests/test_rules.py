"""Unit tests for syntax (LH001), DDL (LH101-LH106), and DML (LH201-LH212) audit rules."""

from __future__ import annotations

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.models import Severity
from lakehouse_doctor.parser import parse_sql_text
from lakehouse_doctor.rules import run_audit, run_audit_with_report


def _rule_ids(sql: str, extra_ddl: str = "") -> set[str]:
    stmts = parse_sql_text((extra_ddl + "\n" + sql).strip())
    catalog = build_catalog(stmts)
    diags = run_audit(stmts, catalog)
    return {d.rule_id for d in diags}


def test_lh001_validates_balanced_ddl_body_and_tail() -> None:
    bad = (
        "CREATE TABLE a (id BIGINT, #@bad\n , ???);",
        "CREATE TABLE b (id BIGINT, invalid nonsense);",
        "CREATE TABLE c (id BIGINT) DISTRIBUTED BY HASH(id) GARBAGE TOKENS;",
    )
    for sql in bad:
        statements = parse_sql_text(sql)
        catalog = build_catalog(statements)
        diagnostics, coverage = run_audit_with_report(statements, catalog)
        assert {d.rule_id for d in diagnostics} == {"LH001"}
        assert not catalog.tables
        assert coverage.parse_errors == 1
        assert not coverage.complete

    assert "LH001" not in _rule_ids(
        "CREATE TABLE d (id BIGINT, dt DATE, total DECIMAL(18, 2) SUM) "
        "AGGREGATE KEY(id, dt) PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS AUTO;"
    )


def test_lh202_percent_only_like_does_not_limit_partitions() -> None:
    ddl = "CREATE TABLE orders (id BIGINT, dt VARCHAR(10)) PARTITION BY RANGE(dt) ();"
    assert "LH202" in _rule_ids("SELECT id FROM orders WHERE dt LIKE '%%';", ddl)
    assert "LH202" not in _rule_ids("SELECT id FROM orders WHERE dt LIKE '2026-12-%';", ddl)


def test_lh203_checks_comparisons_against_literals() -> None:
    ddl = "CREATE TABLE orders (id BIGINT, user_id VARCHAR(30), dt DATE);"
    for predicate in ("id = 'abc'", "123 = user_id", "user_id > -123"):
        assert "LH203" in _rule_ids(f"SELECT id FROM orders WHERE {predicate};", ddl)
    for predicate in (
        "id = -123",
        "user_id = '2026-12-03'",
        "dt = '2026-12-03'",
        "id = CAST('12' AS BIGINT)",
    ):
        assert "LH203" not in _rule_ids(f"SELECT id FROM orders WHERE {predicate};", ddl)


def test_lh211_reports_numeric_narrowing_and_union_without_target_ddl() -> None:
    ddl = """
    CREATE TABLE src (id BIGINT, amount DECIMAL(18, 2));
    CREATE TABLE dst (id BIGINT, amount DECIMAL(18, 2));
    """
    assert "LH211" not in _rule_ids("INSERT INTO dst SELECT id, amount FROM src;", ddl)
    statements = parse_sql_text(ddl + "INSERT INTO dst SELECT amount, id FROM src;")
    findings = [d for d in run_audit(statements, build_catalog(statements)) if d.rule_id == "LH211"]
    assert len(findings) == 2
    assert all(d.severity is Severity.WARNING for d in findings)
    assert "LH211" in _rule_ids("INSERT INTO missing SELECT 1 UNION ALL SELECT 1, 2;")
    assert "LH211" not in _rule_ids("INSERT INTO missing SELECT 1 UNION ALL SELECT 2;")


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


def test_lh105_no_false_positive_when_comment_after_engine_or_key() -> None:
    sql = """
    CREATE TABLE IF NOT EXISTS ods_style_b (
        id BIGINT NOT NULL COMMENT "ID",
        dt DATE NOT NULL COMMENT "分区"
    ) ENGINE=OLAP
    DUPLICATE KEY(id, dt)
    COMMENT "写法B"
    PARTITION BY RANGE(dt) (PARTITION p202611 VALUES [("2026-11-01"), ("2026-12-01")])
    DISTRIBUTED BY HASH(id) BUCKETS 10;
    """
    assert "LH105" not in _rule_ids(sql)


def test_lh001_parse_errors_and_cli_exit_code(tmp_path, capsys) -> None:
    import json

    from lakehouse_doctor.cli import main

    assert "LH001" in _rule_ids("SELEC * FROM ods_order;")
    assert "LH001" in _rule_ids("SELECT * FRM ods_order;")
    assert "LH001" in _rule_ids("INSERT INT dwd_a SELECT 1;")
    assert "LH001" not in _rule_ids("SHOW TABLES;")
    assert "LH001" not in _rule_ids(
        "CREATE TABLE dws_x (dt DATE COMMENT 'd', gmv DECIMAL(18,2) SUM DEFAULT '0' COMMENT 'g') "
        "AGGREGATE KEY(dt) COMMENT 'c' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(dt) BUCKETS 4;"
    )

    typo_file = tmp_path / "typo.sql"
    typo_file.write_text("SELEC * FROM ods_order;\n", encoding="utf-8")
    assert main(["audit", str(typo_file), "--fail-on", "critical"]) == 1
    out = capsys.readouterr().out
    assert "LH001" in out

    assert main(["audit", str(typo_file), "--format", "sarif", "--fail-on", "none"]) == 0
    sarif = json.loads(capsys.readouterr().out)
    assert any(r["ruleId"] == "LH001" for r in sarif["runs"][0]["results"])


def test_lh210_unknown_columns() -> None:
    ddl = """
    CREATE TABLE ods_order (
        order_id BIGINT COMMENT 'id',
        pay_amount DECIMAL(18, 2) COMMENT 'amt',
        dt DATE COMMENT 'dt'
    )
    DUPLICATE KEY(order_id) COMMENT 'ods' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(order_id) BUCKETS 4;
    """
    assert "LH210" in _rule_ids(
        "SELECT order_id, dtt, pay_amount FROM ods_order WHERE dt = '2026-11-01';", ddl
    )
    assert "LH210" in _rule_ids(
        "SELECT o.order_id, o.bad_col FROM ods_order o WHERE o.dt = '2026-11-01';", ddl
    )
    assert "LH210" not in _rule_ids(
        "SELECT order_id, SUM(pay_amount) AS gmv FROM ods_order WHERE dt = '2026-11-01' GROUP BY order_id ORDER BY gmv DESC LIMIT 10;",
        ddl,
    )


def test_lh211_insert_column_count_name_and_type_mismatch() -> None:
    ddl = """
    CREATE TABLE dwd_trade_order (
        order_id BIGINT COMMENT 'id',
        dt DATE COMMENT 'dt',
        user_id BIGINT COMMENT 'uid',
        pay_amount DECIMAL(18, 2) COMMENT 'amt'
    )
    DUPLICATE KEY(order_id) COMMENT 'dwd' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(order_id) BUCKETS 4;

    CREATE TABLE ods_order (
        order_id BIGINT COMMENT 'id',
        dt DATE COMMENT 'dt',
        user_id BIGINT COMMENT 'uid',
        pay_amount DECIMAL(18, 2) COMMENT 'amt',
        shop_id BIGINT COMMENT 'sid'
    )
    DUPLICATE KEY(order_id) COMMENT 'ods' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(order_id) BUCKETS 4;
    """
    # Unknown target column
    assert "LH211" in _rule_ids(
        "INSERT INTO dwd_trade_order (order_id, dt, bad_col) SELECT order_id, dt, user_id FROM ods_order WHERE dt = '2026-11-01';",
        ddl,
    )
    # Count mismatch (3 target vs 4 select)
    assert "LH211" in _rule_ids(
        "INSERT INTO dwd_trade_order (order_id, dt, user_id) SELECT order_id, dt, user_id, pay_amount FROM ods_order WHERE dt = '2026-11-01';",
        ddl,
    )
    # Positional type mismatch (swapped dt DATE and user_id BIGINT)
    swapped = (
        "INSERT INTO dwd_trade_order (order_id, dt, user_id, pay_amount) "
        "SELECT order_id, user_id, dt, pay_amount FROM ods_order WHERE dt = '2026-11-01';"
    )
    assert "LH211" in _rule_ids(swapped, ddl)
    # Clean insert passes
    clean = (
        "INSERT INTO dwd_trade_order (order_id, dt, user_id, pay_amount) "
        "SELECT order_id, dt, user_id, pay_amount FROM ods_order WHERE dt = '2026-11-01';"
    )
    assert "LH211" not in _rule_ids(clean, ddl)


def test_lh212_unpartitioned_insert_overwrite() -> None:
    ddl = """
    CREATE TABLE dwd_trade_order (
        order_id BIGINT COMMENT 'id',
        dt DATE COMMENT 'dt'
    )
    DUPLICATE KEY(order_id) COMMENT 'dwd' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(order_id) BUCKETS 4;

    CREATE TABLE ods_order (
        order_id BIGINT COMMENT 'id',
        dt DATE COMMENT 'dt'
    )
    DUPLICATE KEY(order_id) COMMENT 'ods' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(order_id) BUCKETS 4;
    """
    bad = "INSERT OVERWRITE TABLE dwd_trade_order (order_id, dt) SELECT order_id, dt FROM ods_order WHERE dt = '2026-11-01';"
    good_part = "INSERT OVERWRITE TABLE dwd_trade_order PARTITION (p202611) (order_id, dt) SELECT order_id, dt FROM ods_order WHERE dt = '2026-11-01';"
    good_into = "INSERT INTO dwd_trade_order (order_id, dt) SELECT order_id, dt FROM ods_order WHERE dt = '2026-11-01';"

    assert "LH212" in _rule_ids(bad, ddl)
    assert "LH212" not in _rule_ids(good_part, ddl)
    assert "LH212" not in _rule_ids(good_into, ddl)


def test_lh203_checks_in_between_and_having() -> None:
    ddl = "CREATE TABLE orders (id BIGINT, dt DATE, name VARCHAR(30));"
    assert "LH203" in _rule_ids("SELECT id FROM orders WHERE id IN (1, 'a');", ddl)
    assert "LH203" in _rule_ids("SELECT id FROM orders WHERE id BETWEEN 1 AND 'x';", ddl)
    assert "LH203" in _rule_ids("SELECT id FROM orders GROUP BY id HAVING id = 'x';", ddl)
    assert "LH203" not in _rule_ids(
        "SELECT id FROM orders WHERE id IN (1, 2) AND dt BETWEEN '2026-12-01' AND '2026-12-07' GROUP BY id HAVING id > 0;",
        ddl,
    )
