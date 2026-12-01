"""Tests for SQL scheduler & Jinja template preprocessing."""

from __future__ import annotations

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.lineage import build_lineage
from lakehouse_doctor.parser import parse_sql_text
from lakehouse_doctor.rules import run_audit
from lakehouse_doctor.template_preprocessor import preprocess_sql_templates


def test_preprocess_preserves_line_numbers_and_handles_macros() -> None:
    sql = (
        "-- DolphinScheduler + Airflow + dbt\n"
        "INSERT OVERWRITE TABLE dwd_orders (order_id, dt)\n"
        "SELECT\n"
        "    order_id,\n"
        "    ${biz_date} AS dt\n"
        "FROM {{ ref('ods_orders') }}\n"
        "WHERE dt = #{yesterday}\n"
        "  {% if is_incremental() %}\n"
        "  AND created_at >= '{{ ds }}'\n"
        "  {% endif %}\n"
        "LIMIT ${limit_rows};\n"
    )
    sanitized, vars_found = preprocess_sql_templates(sql)
    assert sanitized.count("\n") == sql.count("\n")
    assert {"biz_date", "yesterday", "ds", "limit_rows"} <= set(vars_found)
    assert "FROM ods_orders" in sanitized
    assert "LIMIT 100;" in sanitized
    assert "'{{ ds }}'" in sanitized  # Inside single-quoted literal stays valid SQL


def test_templated_sql_parses_into_ast_for_audit_and_lineage() -> None:
    sql = """
    CREATE TABLE ods_orders (
        order_id BIGINT COMMENT 'id',
        user_id VARCHAR(64) COMMENT 'uid',
        dt STRING COMMENT 'dt'
    )
    DUPLICATE KEY(order_id)
    COMMENT 'ods'
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(order_id) BUCKETS 4;

    CREATE TABLE ods_users (
        id BIGINT COMMENT 'id',
        dt STRING COMMENT 'dt'
    )
    DUPLICATE KEY(id)
    COMMENT 'users'
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(id) BUCKETS 4;

    CREATE TABLE dwd_orders (
        order_id BIGINT COMMENT 'id',
        dt STRING COMMENT 'dt'
    )
    DUPLICATE KEY(order_id)
    COMMENT 'dwd'
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(order_id) BUCKETS 4;

    INSERT OVERWRITE TABLE dwd_orders (order_id, dt)
    SELECT
        o.order_id,
        o.dt
    FROM ${ods_db}.ods_orders o
    JOIN {{ source('ods', 'ods_users') }} u
      ON o.user_id = u.id
     AND o.dt = u.dt
    WHERE o.dt = ${biz_date}
      {% if filter_paid %}
      AND o.dt >= '#{start_dt}'
      {% endif %};
    """
    stmts = parse_sql_text(sql)
    dml = stmts[-1]
    assert dml.expression is not None
    assert dml.parse_error is None

    catalog = build_catalog(stmts)
    diags = run_audit(stmts, catalog)
    rule_ids = {d.rule_id for d in diags}
    # Implicit type cast between ods_orders.user_id (VARCHAR) and ods_users.id (BIGINT) still caught!
    assert "LH203" in rule_ids

    graph = build_lineage(stmts, catalog)
    pairs = {(e.source, e.target) for e in graph.table_edges}
    assert ("ods_orders", "dwd_orders") in pairs
    assert ("ods_users", "dwd_orders") in pairs
