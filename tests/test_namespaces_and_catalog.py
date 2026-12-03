"""Tests for namespaces, order-independent catalog building, CTAS schemas, and online merges."""

from __future__ import annotations

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.models import infer_layer
from lakehouse_doctor.online import (
    collect_missing_table_refs,
    explain_statements_online,
    fetch_online_catalog,
    merge_catalogs,
)
from lakehouse_doctor.parser import parse_sql_text
from lakehouse_doctor.rules import run_audit, run_audit_with_report


def test_duplicate_ddl_across_files_marks_catalog_and_audit_coverage() -> None:
    statements = [
        *parse_sql_text("CREATE TABLE dw.orders (id BIGINT);", file_path="first.sql"),
        *parse_sql_text("CREATE TABLE other.orders (id BIGINT);", file_path="other.sql"),
        *parse_sql_text("CREATE TABLE dw.orders (id VARCHAR(32));", file_path="last.sql"),
        *parse_sql_text("SELECT id FROM dw.orders;", file_path="query.sql"),
    ]
    catalog = build_catalog(statements)
    assert len(catalog.schema_conflicts) == 1
    conflict = catalog.schema_conflicts[0]
    assert conflict["table"] == "dw.orders"
    assert conflict["source_files"] == ["first.sql", "last.sql"]
    assert catalog.get("dw.orders").get_column("id").normalized_type == "STRING"
    for target in ({"first.sql"}, {"last.sql"}, {"query.sql"}):
        _, coverage = run_audit_with_report(statements, catalog, target_files=target)
        assert not coverage.complete
        assert coverage.indeterminate_checks == [conflict]

    _, coverage = run_audit_with_report(statements, catalog, target_files={"other.sql"})
    assert coverage.complete


def test_broken_ddl_triggers_lh001_and_does_not_enter_catalog() -> None:
    sql = """
    CREATE TABLE orders (;
    CREATE TABLE half_open (id INT, name VARCHAR(32);
    CREATE TABLE valid_orders (id BIGINT COMMENT 'id')
    DUPLICATE KEY(id) COMMENT 'ok' DISTRIBUTED BY HASH(id) BUCKETS 4;
    """
    stmts = parse_sql_text(sql)
    catalog = build_catalog(stmts)
    assert list(catalog.tables.keys()) == ["valid_orders"]
    assert catalog.get("orders") is None
    assert catalog.get("half_open") is None

    diags = run_audit(stmts, catalog)
    lh001_lines = [d.line for d in diags if d.rule_id == "LH001"]
    assert len(lh001_lines) == 2


def test_three_part_catalog_strict_namespace_and_infer_layer() -> None:
    ddl = """
    CREATE TABLE cat_a.sales.orders (
        order_id BIGINT COMMENT 'id',
        dt DATE COMMENT 'dt'
    )
    DUPLICATE KEY(order_id)
    COMMENT 'a'
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(order_id) BUCKETS 4;

    CREATE TABLE cat_b.sales.orders (
        order_id VARCHAR(64) COMMENT 'id',
        dt DATE COMMENT 'dt'
    )
    DUPLICATE KEY(order_id)
    COMMENT 'b'
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(order_id) BUCKETS 4;
    """
    catalog = build_catalog(parse_sql_text(ddl))

    assert "cat_a.sales.orders" in catalog.tables
    assert "cat_b.sales.orders" in catalog.tables
    assert catalog.resolve("cat_a.sales.orders")[0].get_column("order_id").normalized_type == "INT"
    assert (
        catalog.resolve("cat_b.sales.orders")[0].get_column("order_id").normalized_type == "STRING"
    )

    schema_ambig, status_ambig, candidates = catalog.resolve("sales.orders")
    assert schema_ambig is None
    assert status_ambig == "ambiguous"
    assert candidates == ["cat_a.sales.orders", "cat_b.sales.orders"]
    assert catalog.resolve("orders")[1] == "ambiguous"
    assert catalog.resolve("nonexistent.orders") == (None, "missing", [])

    # Database/schema layer takes precedence over bare table prefix when explicit
    assert infer_layer("ods.dwd_trade") == "ODS"
    assert infer_layer("dw.dwd_orders") == "DWD"
    assert infer_layer("ads_gmv") == "ADS"


def test_order_independent_alter_ctas_and_session_use_scoping() -> None:
    # ALTER appearing in an earlier file before CREATE TABLE must still take effect
    alter_first = """
    ALTER TABLE ods.events ADD COLUMN coupon_amt DECIMAL(10, 2);
    ALTER TABLE ods.events RENAME COLUMN user_id TO account_id;
    ALTER TABLE ods.events RENAME COLUMN dt TO biz_dt;
    ALTER TABLE ods.events DROP COLUMN event_id;
    """
    create_later = """
    CREATE TABLE ods.events (
        event_id BIGINT COMMENT 'id',
        user_id BIGINT COMMENT 'uid',
        dt DATE COMMENT 'dt'
    )
    PRIMARY KEY(event_id, dt)
    COMMENT 'events'
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(user_id) BUCKETS 4;

    CREATE TABLE dwd.events_ctas AS
    SELECT account_id, coupon_amt, biz_dt FROM ods.events WHERE biz_dt = '2026-12-01';

    SELECT account_id, coupon_amt FROM dwd.events_ctas;
    """
    stmts = parse_sql_text(alter_first, file_path="01_alter.sql") + parse_sql_text(
        create_later, file_path="02_create.sql"
    )
    catalog = build_catalog(stmts)

    events = catalog.get("ods.events")
    assert events is not None
    assert events.layer == "ODS"
    assert events.get_column("coupon_amt") is not None
    assert events.key_columns == ["biz_dt"]
    assert events.partition_columns == ["biz_dt"]
    assert events.bucket_columns == ["account_id"]

    # CTAS inferred schema exposes columns & types for downstream audit
    ctas_tbl = catalog.get("dwd.events_ctas")
    assert ctas_tbl is not None
    assert ctas_tbl.get_column("coupon_amt").normalized_type == "DECIMAL"
    diags = run_audit(stmts, catalog)
    assert not any(d.rule_id == "LH210" for d in diags)

    # USE CATALOG paimon isolates Flink lookup table names from Doris dim.dim_user
    cross_engine = """
    CREATE TABLE dim.dim_user (
        id BIGINT COMMENT 'id',
        name STRING COMMENT 'name'
    ) DUPLICATE KEY(id) COMMENT 'doris' DISTRIBUTED BY HASH(id) BUCKETS 4;

    USE CATALOG paimon;
    USE ods_db;
    CREATE TABLE paimon.ods_db.ods_pm_orders (
        order_id BIGINT,
        user_id BIGINT
    ) WITH ('connector' = 'paimon', 'changelog-producer' = 'input', 'snapshot.time-retained' = '7 d');

    SELECT o.order_id
    FROM ods_pm_orders o
    JOIN dim_user u ON o.user_id = u.id;
    """
    cross_stmts = parse_sql_text(cross_engine)
    cross_cat = build_catalog(cross_stmts)
    cross_diags = run_audit(cross_stmts, cross_cat)
    assert not any(d.rule_id == "LH203" for d in cross_diags)


def test_online_merge_selective_fetch_and_template_explain_guard() -> None:
    class _Cursor:
        def __init__(self, executed: list[str]) -> None:
            self._executed = executed
            self._ddls = {
                "dwd.orders": "CREATE TABLE `orders` (`id` bigint, `dt` date) DUPLICATE KEY(`id`) DISTRIBUTED BY HASH(`id`) BUCKETS 4;",
                "ods.orders": "CREATE TABLE `orders` (`id` varchar(32), `dt` date) DUPLICATE KEY(`id`) DISTRIBUTED BY HASH(`id`) BUCKETS 4;",
                "dim.users": "CREATE TABLE `users` (`id` bigint) DUPLICATE KEY(`id`) DISTRIBUTED BY HASH(`id`) BUCKETS 4;",
            }
            self._rows: list[tuple[str, str]] = []

        def __enter__(self) -> _Cursor:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, sql: str) -> None:
            self._executed.append(sql)
            if "SHOW CREATE TABLE" in sql.upper():
                raw = sql.split("SHOW CREATE TABLE", 1)[1].strip().replace("`", "")
                ddl = self._ddls.get(raw, "")
                self._rows = [(raw.split(".")[-1], ddl)] if ddl else []

        def fetchall(self) -> list[tuple[str, str]]:
            return self._rows

        def fetchone(self) -> tuple[str, str] | None:
            return self._rows[0] if self._rows else None

    class _Conn:
        def __init__(self) -> None:
            self.executed: list[str] = []

        def cursor(self) -> _Cursor:
            return _Cursor(self.executed)

        def close(self) -> None:
            return None

    local_sql = """
    CREATE TABLE ods.orders (id BIGINT, dt DATE) DUPLICATE KEY(id) PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    SELECT o.id FROM ods.orders o JOIN dim.users u ON o.id = u.id JOIN dwd.orders d ON o.id = d.id;
    SELECT id FROM ${dyn_db}.orders;
    SELECT id FROM ods.orders WHERE ${where_cond};
    """
    stmts = parse_sql_text(local_sql)
    local_cat = build_catalog(stmts)
    missing = collect_missing_table_refs(stmts, local_cat)
    assert missing == ["dim.users", "dwd.orders"]

    conn = _Conn()
    online_cat = fetch_online_catalog(
        "mysql://ro:pwd@127.0.0.1:9030/ods",
        tables=missing,
        connection_factory=lambda **kw: conn,
    )
    # Selective fetch never runs SHOW TABLES and never drops dwd.orders on merge
    assert not any(c.upper().startswith("SHOW TABLES") for c in conn.executed)
    merged = merge_catalogs(local_cat, online_cat)
    assert merged.get("ods.orders").get_column("id").normalized_type == "INT"
    assert merged.get("dwd.orders") is not None
    assert merged.get("dim.users") is not None

    # EXPLAIN must skip unresolved `${dyn_db}.orders` and standalone `WHERE ${where_cond}`
    explain_conn = _Conn()
    explain_statements_online(
        "mysql://ro:pwd@127.0.0.1:9030/ods",
        stmts,
        connection_factory=lambda **kw: explain_conn,
    )
    assert len(explain_conn.executed) == 1
    assert "dim.users" in explain_conn.executed[0]


def test_use_catalog_and_use_db_do_not_trigger_missing_tables() -> None:
    from lakehouse_doctor.rules import run_audit_with_report

    sql = """
    USE CATALOG mycat;
    USE mydb;
    CREATE TABLE t1 (
        id BIGINT COMMENT 'id',
        dt DATE COMMENT 'dt'
    ) DUPLICATE KEY(id) COMMENT 't1'
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(id) BUCKETS 4;

    SELECT id FROM t1 WHERE dt = '2026-12-01';
    """
    stmts = parse_sql_text(sql)
    cat = build_catalog(stmts)
    diags, cov = run_audit_with_report(stmts, cat, file_count=1)
    assert diags == []
    assert cov.missing_tables == []
    assert cov.complete is True
