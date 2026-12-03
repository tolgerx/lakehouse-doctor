"""Regressions distilled from a real-world open-source SQL stress corpus.

Sources covered: Apache Doris regression tests & docs, StarRocks docs, Apache Paimon Flink/Spark docs,
and layered Hive/MaxCompute/Spark warehouse repositories. Every case is a minimal, anonymized SQL
snippet; no external repository file is copied here.
"""

from __future__ import annotations

import pytest

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.cli import main
from lakehouse_doctor.parser import parse_sql_files, parse_sql_text
from lakehouse_doctor.rules import run_audit
from lakehouse_doctor.template_preprocessor import normalize_engine_syntax, preprocess_sql_templates

DORIS_PARTITIONED = (
    "CREATE TABLE t (id BIGINT, dt DATE, v STRING) ENGINE=OLAP DUPLICATE KEY(id) "
    "PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 1;"
)


def _rule_ids(sql: str, dialect: str = "auto") -> set[str]:
    statements = parse_sql_text(sql, dialect=dialect)
    catalog = build_catalog(statements)
    return {diag.rule_id for diag in run_audit(statements, catalog)}


def test_non_utf8_sql_files_are_decoded_with_fallback_encodings(tmp_path) -> None:
    (tmp_path / "gbk.sql").write_bytes(
        'CREATE TABLE ods_gbk (id BIGINT COMMENT "编号") ENGINE=OLAP DUPLICATE KEY(id) '
        "DISTRIBUTED BY HASH(id) BUCKETS 1;".encode("gbk")
    )
    (tmp_path / "latin.sql").write_bytes(
        b'CREATE TABLE ods_latin (a INT COMMENT "caf\xe9") ENGINE=OLAP DUPLICATE KEY(a) DISTRIBUTED BY HASH(a) BUCKETS 1;'
    )
    (tmp_path / "bom.sql").write_bytes(
        b"\xef\xbb\xbfCREATE TABLE ods_bom (a INT) ENGINE=OLAP DUPLICATE KEY(a) DISTRIBUTED BY HASH(a) BUCKETS 1;"
    )

    catalog = build_catalog(parse_sql_files(tmp_path))
    assert catalog.get("ods_gbk").get_column("id").comment == "编号"
    assert catalog.get("ods_latin").get_column("a").comment == "café"
    assert catalog.get("ods_bom") is not None
    assert main(["audit", str(tmp_path), "--fail-on", "none"]) == 0


def test_pathological_nesting_is_reported_as_parse_error_not_a_crash() -> None:
    sql = "SELECT " + "(" * 3000 + "1" + ")" * 3000 + " FROM t;"
    statements = parse_sql_text(sql)
    assert statements[0].expression is None
    assert statements[0].parse_error
    assert "LH001" in _rule_ids(sql)


def test_doris_starrocks_insert_only_clauses_are_not_parse_errors() -> None:
    sql = "\n".join(
        [
            "CREATE TABLE test (c1 INT, c2 INT) ENGINE=OLAP DUPLICATE KEY(c1) PARTITION BY RANGE(c1) () DISTRIBUTED BY HASH(c1) BUCKETS 1;",
            "INSERT INTO test PARTITION(p1, p2) WITH LABEL `label1` SELECT * FROM test2;",
            "INSERT INTO test WITH LABEL `label1` (c1, c2) SELECT * FROM test2;",
            'INSERT OVERWRITE TABLE list1 PARTITION(*) WITH LABEL `iot_auto_txn` VALUES ("SHANGHAI");',
            'INSERT INTO insert_wiki_edit PROPERTIES("timeout" = "2") SELECT * FROM source_wiki_edit;',
        ]
    )
    rule_ids = _rule_ids(sql)
    assert "LH001" not in rule_ids
    assert "LH205" in rule_ids  # positional INSERT is still audited once the statement parses
    assert "LH001" in _rule_ids(
        "INSERT INTO t SELECT FROM WHERE;"
    )  # genuinely broken DML still fails


def test_bare_partition_selection_and_drop_partition_are_not_parse_errors() -> None:
    for query in (
        "select id, v from t partition p1 where id = 1;",
        "select id from t partition (p1);",
    ):
        rule_ids = _rule_ids(DORIS_PARTITIONED + query)
        assert "LH001" not in rule_ids
        assert "LH202" not in rule_ids
        assert "LH210" not in rule_ids  # the partition name is not a column reference
    assert "LH202" in _rule_ids(DORIS_PARTITIONED + "select id from t where id = 1;")

    alter = "ALTER TABLE t1 DROP PARTITION IF EXISTS partition_a;\nALTER TABLE t1 DROP PARTITION partition_c, DROP PARTITION partition_d;"
    assert "LH001" not in _rule_ids(alter)


def test_starrocks_insert_overwrite_without_table_keyword_with_label_parses() -> None:
    sql = (
        "CREATE TABLE test (c1 INT, c2 INT) ENGINE=OLAP DUPLICATE KEY(c1) PARTITION BY RANGE(c1) () DISTRIBUTED BY HASH(c1) BUCKETS 1;\n"
        "INSERT OVERWRITE test PARTITION(p1, p2) WITH LABEL `label1` SELECT c1, c2 FROM test3;\n"
        "INSERT OVERWRITE test WITH LABEL `label1` (c1, c2) SELECT c1, c2 from test3;"
    )
    rule_ids = _rule_ids(sql)
    assert "LH001" not in rule_ids
    assert "LH205" in rule_ids  # first statement: positional INSERT


def test_bare_shell_variables_are_treated_as_template_placeholders() -> None:
    ddl = """CREATE TABLE $table1 (
            k1 DATE,
            k2 INT,
            V1 VARCHAR(2048) REPLACE
        ) PARTITION BY RANGE (k1) (
            PARTITION p1 VALUES LESS THAN ("2022-01-01") ("storage_policy" = "$policy_name")
        )
        DISTRIBUTED BY HASH(k2) BUCKETS 1;"""
    statements = parse_sql_text(ddl)
    assert statements[0].expression is None  # partition-level properties are beyond sqlglot
    assert "LH001" not in _rule_ids(ddl)  # ... but the DDL still has a valid CREATE TABLE shape
    assert "LH001" not in _rule_ids(ddl + "select * from $table1 partition p20221220 order by k1;")
    assert '"$policy_name"' in preprocess_sql_templates(ddl)[0]  # quoted occurrences stay untouched


def test_utility_statements_with_engine_specific_syntax_are_not_parse_errors() -> None:
    sql = "\n".join(
        [
            "REFRESH MATERIALIZED VIEW mv1 INCREMENTAL FALLBACK;",
            "REFRESH MATERIALIZED VIEW mv1 INCREMENTAL WITH DRY RUN LIMIT 100;",
            "REFRESH MATERIALIZED VIEW ${mvName} AUTO;",
            "COPY INTO '/export/users_backup/' FROM my_db.users FILE_FORMAT = (TYPE = CSV, HEADER = TRUE);",
            "EXECUTE STATEMENT SET BEGIN INSERT INTO a SELECT * FROM b;",
            "END;",
            "ALTER TABLE compaction_test COMPACT;",
        ]
    )
    assert "LH001" not in _rule_ids(sql)
    sanitized, _ = preprocess_sql_templates("CREATE VIEW ${view_name} AS SELECT 1;")
    assert "CREATE VIEW __lh_var__ AS SELECT 1;" in sanitized


def test_spark_replace_table_is_parsed_and_registered() -> None:
    sql = "REPLACE TABLE my_table (id BIGINT, name STRING, dt STRING) USING paimon PARTITIONED BY (dt);"
    table = build_catalog(parse_sql_text(sql)).get("my_table")
    assert table is not None
    assert list(table.columns) == ["id", "name", "dt"]
    assert table.partition_columns == ["dt"]
    assert "LH001" not in _rule_ids(sql)


def test_create_table_comments_key_columns_and_dotted_names_parse_correctly() -> None:
    sql = """CREATE TABLE IF NOT EXISTS /* hint */ `dw`.`ods_order` (
    `key` VARCHAR(64) COMMENT 'business key',
    INDEX idx_key (`key`) USING INVERTED,
    create_time DATETIME,
    change_type STRING, -- INSERT, UPDATE, DELETE
    old_data STRING
) ENGINE=OLAP DUPLICATE KEY(`key`)
PARTITION BY RANGE(create_time) ()
DISTRIBUTED BY HASH(`key`) BUCKETS 1;"""
    table = build_catalog(parse_sql_text(sql)).get("dw.ods_order")
    assert table is not None
    assert (table.name, table.database) == ("ods_order", "dw")
    assert list(table.columns) == ["key", "create_time", "change_type", "old_data"]
    assert table.partition_columns == ["create_time"]

    rule_ids = _rule_ids(
        sql + "SELECT `key`, old_data FROM dw.ods_order WHERE create_time = '2026-11-01';"
    )
    assert "LH210" not in rule_ids
    assert "LH103" not in rule_ids

    # A table name that is purely a template variable carries no schema; never register a placeholder
    assert not build_catalog(parse_sql_text("CREATE TABLE `${tbl}` (a INT);")).tables


@pytest.mark.parametrize(
    ("ddl", "expected_partition", "typed_column"),
    [
        (
            "CREATE TABLE t (a DATETIME) ENGINE=OLAP DUPLICATE KEY(a) "
            "AUTO PARTITION BY RANGE(date_trunc(a, 'day')) () DISTRIBUTED BY RANDOM;",
            ["a"],
            None,
        ),
        (
            "CREATE TABLE t (a INT, ts DATETIME) ENGINE=OLAP DUPLICATE KEY(a) "
            "PARTITION BY date_trunc('day', ts) DISTRIBUTED BY RANDOM BUCKETS 1;",
            ["ts"],
            None,
        ),
        (
            "CREATE TABLE dws_uv_detail_day (id BIGINT) partitioned by(dt string) stored as parquet;",
            ["dt"],
            "STRING",
        ),
        (
            "CREATE TABLE t (a INT, c2 INT) ENGINE=OLAP DUPLICATE KEY(a) "
            "PARTITION BY RANGE(c2) (PARTITION p1 VALUES LESS THAN MAXVALUE) DISTRIBUTED BY HASH(a) BUCKETS 1;",
            ["c2"],
            None,
        ),
        ("CREATE TABLE t (a INT) PARTITIONED BY (ds STRING, hr STRING);", ["ds", "hr"], "STRING"),
        ("CREATE TABLE t (id BIGINT, dt STRING) PARTITIONED BY dt;", ["dt"], None),
    ],
)
def test_partition_column_extraction_across_dialects(
    ddl: str, expected_partition: list[str], typed_column
) -> None:
    catalog = build_catalog(parse_sql_text(ddl))
    table = catalog.get("t") or catalog.get("dws_uv_detail_day")
    assert table is not None
    assert table.partition_columns == expected_partition
    assert all(col in table.columns for col in expected_partition)
    if typed_column is not None:
        for col in expected_partition:
            assert table.get_column(col).data_type.upper() == typed_column
    assert "LH103" not in _rule_ids(ddl)


def test_hive_typed_partition_columns_are_not_unknown_columns() -> None:
    sql = "CREATE TABLE dwd_log (id BIGINT) PARTITIONED BY (ds STRING);\nSELECT id, ds FROM dwd_log WHERE ds = '${bizdate}';"
    rule_ids = _rule_ids(sql)
    assert "LH210" not in rule_ids
    assert "LH202" not in rule_ids


def test_static_partition_insert_excludes_partition_column_from_count() -> None:
    ddl = (
        "CREATE TABLE daily_orders (order_id BIGINT, price BIGINT, dt STRING) PARTITIONED BY (dt);"
    )
    assert "LH211" not in _rule_ids(
        ddl
        + "INSERT OVERWRITE daily_orders PARTITION (dt = '2026-09-02') SELECT CAST(3 AS BIGINT), CAST(300 AS BIGINT);"
    )
    assert "LH211" not in _rule_ids(
        "CREATE TABLE customer_changes (id BIGINT) PARTITIONED BY (ds STRING);"
        "INSERT INTO customer_changes PARTITION (ds = '${bizdate}') SELECT 1;"
    )
    # Dynamic partition targets must still include the partition column in the projection
    assert "LH211" in _rule_ids(
        ddl + "INSERT OVERWRITE daily_orders PARTITION (dt) SELECT CAST(3 AS BIGINT);"
    )


def test_date_string_literals_are_not_positional_type_mismatches() -> None:
    ddl = "CREATE TABLE t (dt DATETIME, v BIGINT) ENGINE=OLAP DUPLICATE KEY(dt) DISTRIBUTED BY HASH(dt) BUCKETS 1;"
    assert "LH211" not in _rule_ids(ddl + "INSERT INTO t (dt, v) SELECT '2023-04-20 16:00:00', 1;")
    assert "LH211" in _rule_ids(ddl + "INSERT INTO t (dt, v) SELECT 'not-a-date', 'abc';")


def test_join_with_where_predicate_is_not_a_cartesian_product() -> None:
    ddl = "CREATE TABLE t1 (id BIGINT); CREATE TABLE t2 (id BIGINT, v INT);"
    assert "LH206" not in _rule_ids(ddl + "SELECT t2.v FROM t1 JOIN t2 WHERE t1.id = t2.id;")
    assert "LH206" not in _rule_ids(ddl + "SELECT b.v FROM t1 a CROSS JOIN t2 b WHERE a.id = b.id;")
    assert "LH206" in _rule_ids(ddl + "SELECT t2.v FROM t1 JOIN t2;")
    assert "LH206" in _rule_ids(ddl + "SELECT t2.v FROM t1 CROSS JOIN t2;")


def test_paimon_system_columns_are_not_unknown_columns() -> None:
    sql = (
        "CREATE TABLE t (id BIGINT, pt STRING) PARTITIONED BY (pt);"
        "SELECT __paimon_file_path, __paimon_partition, __paimon_bucket, __paimon_row_index, id FROM t WHERE pt = 'a';"
    )
    assert "LH210" not in _rule_ids(sql)


def test_lh103_skips_ctas_and_like_tables() -> None:
    sql = "CREATE TABLE ods_orders_like LIKE ods_orders;\nCREATE TABLE ods_orders_ctas AS SELECT * FROM ods_orders;"
    assert "LH103" not in _rule_ids(sql)


def test_column_list_line_comments_do_not_split_columns() -> None:
    sql = """CREATE TABLE customer_changes (
    customer_id STRING,
    change_type STRING, -- INSERT, UPDATE, DELETE
    old_data STRING,   -- JSON representation of old data
    new_data STRING,
    change_timestamp DATETIME,
    processed BOOLEAN
)
PARTITIONED BY (ds STRING);
INSERT INTO customer_changes PARTITION (ds = '${bizdate}')
SELECT customer_id, change_type, old_data, new_data, change_timestamp, processed FROM source_changes;"""
    table = build_catalog(parse_sql_text(sql)).get("customer_changes")
    assert list(table.columns) == [
        "customer_id",
        "change_type",
        "old_data",
        "new_data",
        "change_timestamp",
        "processed",
        "ds",
    ]
    assert "LH211" not in _rule_ids(sql)


def test_normalize_engine_syntax_preserves_line_numbers() -> None:
    sql = "INSERT INTO t\nWITH LABEL `l1`\nSELECT 1;\nALTER TABLE t\nDROP PARTITION IF EXISTS p1;\n"
    assert normalize_engine_syntax(sql).count("\n") == sql.count("\n")

    # Escaped / doubled quotes and parentheses inside string values must not break PROPERTIES(...) stripping
    esc_sql = 'INSERT INTO t PROPERTIES("k" = "it\'s (ok)", "q" = "a\\"b)") SELECT c1 FROM src;'
    normalized = normalize_engine_syntax(esc_sql)
    assert "PROPERTIES" not in normalized
    assert "SELECT c1 FROM src;" in normalized


def test_doris_v2_v3_type_families_and_subquery_where_join() -> None:
    from lakehouse_doctor.models import normalize_type_family

    assert normalize_type_family("DECIMALV3(18, 2)") == "DECIMAL"
    assert normalize_type_family("DATEV2") == "DATE"

    ddl = (
        "CREATE TABLE t1 (id BIGINT, amt DECIMALV3(18, 2), dt DATEV2) "
        "DUPLICATE KEY(id) PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 2;\n"
        "CREATE TABLE t2 (id BIGINT, user_id VARCHAR(32)) "
        "DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 2;\n"
    )
    sql = (
        ddl
        + "SELECT a.id FROM (SELECT id FROM t1 WHERE dt = '2026-12-01') a JOIN t2 b WHERE a.id = b.id;"
    )
    rule_ids = _rule_ids(sql)
    assert "LH206" not in rule_ids
