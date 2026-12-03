"""Tests for key_columns extraction and DQC assertion SQL generation."""

from __future__ import annotations

from pathlib import Path

import pytest

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.dqc import generate_dqc
from lakehouse_doctor.lineage import build_lineage
from lakehouse_doctor.parser import parse_sql_files, parse_sql_text


def test_catalog_key_columns_and_dqc_suite() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    stmts = parse_sql_files(repo_root / "examples" / "ecommerce_lakehouse")
    catalog = build_catalog(stmts)
    graph = build_lineage(stmts, catalog)

    assert catalog.get("ods_orders").key_columns == ["order_id", "dt"]
    assert catalog.get("dwd_order_detail").key_columns == ["order_id", "dt"]
    assert catalog.get("dws_user_order_1d").key_columns == ["dt", "user_id", "vip_level"]

    full_suite = generate_dqc(catalog, graph, date_var="2026-11-30")
    categories = {c.category for c in full_suite.checks}
    assert categories == {"freshness", "uniqueness", "null_rate", "non_negative"}

    dwd_suite = generate_dqc(catalog, graph, target_table="dwd_order_detail", date_var="${biz_date}")
    dwd_cats = {c.category for c in dwd_suite.checks}
    assert dwd_cats == {"freshness", "uniqueness", "null_rate", "non_negative"}
    assert len(dwd_suite.checks) == 4

    sql_text = dwd_suite.to_sql()
    assert "GROUP BY order_id, dt" in sql_text
    assert "HAVING COUNT(*) > 1" in sql_text
    assert "CONCAT_WS" not in sql_text
    assert "pay_amount < 0" in sql_text
    assert "DQC_RECON_" not in sql_text

    # Token-boundary check: `discount` must NOT be mistaken for `cnt`
    disc_stmts = parse_sql_text(
        "CREATE TABLE dwd_sales (id BIGINT, discount DECIMAL(10, 2), order_cnt BIGINT) "
        "DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 4;"
    )
    disc_cat = build_catalog(disc_stmts)
    disc_suite = generate_dqc(disc_cat, build_lineage(disc_stmts, disc_cat))
    non_neg = next(c for c in disc_suite.checks if c.category == "non_negative")
    assert "order_cnt < 0" in non_neg.sql
    assert "discount < 0" not in non_neg.sql


@pytest.mark.parametrize(("load", "expected"), [
    ("INSERT OVERWRITE target SELECT src.id, src.dt FROM src;", True),
    ("INSERT INTO target SELECT src.id, src.dt FROM src;", False),
    ("INSERT OVERWRITE target BY NAME SELECT src.id, src.dt FROM src;", False),
    ("INSERT OVERWRITE target PARTITION (p1) SELECT src.id, src.dt FROM src;", False),
    ("INSERT OVERWRITE target SELECT src.id, src.dt FROM src WHERE src.id > 0;", False),
    ("INSERT OVERWRITE target SELECT DISTINCT src.id, src.dt FROM src;", False),
    ("INSERT OVERWRITE target SELECT src.id, src.dt FROM src JOIN dim ON dim.id = src.id;", False),
    ("INSERT OVERWRITE target SELECT src.id, src.dt FROM src GROUP BY src.id, src.dt;", False),
    ("INSERT OVERWRITE target SELECT src.id, src.dt FROM src; INSERT INTO target VALUES (1, '2026-01-01');", False),
    ("INSERT OVERWRITE target SELECT CAST(src.id AS INT), src.dt FROM src;", False),
])
def test_reconcile_only_a_single_same_grain_overwrite(load: str, expected: bool) -> None:
    statements = parse_sql_text(
        "CREATE TABLE src (id BIGINT, dt DATE) UNIQUE KEY(id, dt) PARTITION BY RANGE(dt) ();"
        "CREATE TABLE target (oid BIGINT, ds DATE) UNIQUE KEY(oid, ds) PARTITION BY RANGE(ds) ();"
        "CREATE TABLE dim (id BIGINT) UNIQUE KEY(id);"
        + load
    )
    catalog = build_catalog(statements)
    suite = generate_dqc(catalog, build_lineage(statements, catalog), target_table="target", date_var="2026-01-01")
    checks = [check for check in suite.checks if check.category == "reconciliation"]
    assert bool(checks) is expected
    if expected:
        assert len(checks) == 1
        assert "tgt.cnt = src.cnt" in checks[0].sql
        assert "FROM target WHERE ds = '2026-01-01'" in checks[0].sql
        assert "FROM src WHERE dt = '2026-01-01'" in checks[0].sql
