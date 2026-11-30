"""Tests for key_columns extraction and DQC assertion SQL generation."""

from __future__ import annotations

from pathlib import Path

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.dqc import generate_dqc
from lakehouse_doctor.lineage import build_lineage
from lakehouse_doctor.parser import parse_sql_files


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
    assert {"freshness", "uniqueness", "null_rate", "non_negative", "reconciliation"} <= categories

    dwd_suite = generate_dqc(catalog, graph, target_table="dwd_order_detail", date_var="${biz_date}")
    dwd_cats = {c.category for c in dwd_suite.checks}
    assert dwd_cats == {"freshness", "uniqueness", "null_rate", "non_negative", "reconciliation"}
    assert len(dwd_suite.checks) == 6

    sql_text = dwd_suite.to_sql()
    assert "COUNT(*) - COUNT(DISTINCT CONCAT_WS('#', order_id, dt))" in sql_text
    assert "pay_amount < 0" in sql_text
    assert "FROM (SELECT COUNT(*) AS cnt FROM dwd_order_detail WHERE dt = '${biz_date}') tgt" in sql_text
