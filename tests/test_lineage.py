"""Tests for cross-file table/column lineage, CTEs, UNION ALL, and impact analysis."""

from __future__ import annotations

from pathlib import Path

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.lineage import analyze_impact, build_lineage, to_mermaid
from lakehouse_doctor.parser import parse_sql_files, parse_sql_text


def test_ecommerce_end_to_end_lineage_and_impact() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    stmts = parse_sql_files(repo_root / "examples" / "ecommerce_lakehouse")
    catalog = build_catalog(stmts)
    graph = build_lineage(stmts, catalog)

    table_pairs = {(e.source, e.target) for e in graph.table_edges}
    assert ("ods_orders", "dwd_order_detail") in table_pairs
    assert ("ods_users", "dwd_order_detail") in table_pairs
    assert ("dwd_order_detail", "dws_user_order_1d") in table_pairs
    assert ("dws_user_order_1d", "ads_gmv_dashboard") in table_pairs

    downstream = analyze_impact(graph, "ods_orders", target_column="pay_amount", direction="downstream")
    paths = {" -> ".join(n.path) for n in downstream.affected}
    assert "ods_orders.pay_amount -> dwd_order_detail.pay_amount" in paths
    assert "ods_orders.pay_amount -> dwd_order_detail.pay_amount -> dws_user_order_1d.total_gmv" in paths
    assert (
        "ods_orders.pay_amount -> dwd_order_detail.pay_amount -> dws_user_order_1d.total_gmv -> ads_gmv_dashboard.total_gmv"
        in paths
    )

    upstream = analyze_impact(graph, "ads_gmv_dashboard", target_column="total_gmv", direction="upstream")
    upstream_cols = {f"{n.table}.{n.column}" for n in upstream.affected}
    assert "dws_user_order_1d.total_gmv" in upstream_cols
    assert "dwd_order_detail.pay_amount" in upstream_cols
    assert "ods_orders.pay_amount" in upstream_cols

    mermaid = to_mermaid(graph)
    assert "flowchart LR" in mermaid
    assert "ods_orders --> dwd_order_detail" in mermaid


def test_union_all_and_ctas_lineage() -> None:
    sql = """
    CREATE TABLE ods_a (id BIGINT, amt DECIMAL(10, 2)) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 2;
    CREATE TABLE ods_b (id BIGINT, amt DECIMAL(10, 2)) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 2;

    CREATE VIEW dwd_union AS
    SELECT id, amt AS total_amt FROM ods_a
    UNION ALL
    SELECT id, amt AS total_amt FROM ods_b;
    """
    stmts = parse_sql_text(sql)
    catalog = build_catalog(stmts)
    graph = build_lineage(stmts, catalog)

    col_sources = {
        (e.source_table, e.source_column, e.target_table, e.target_column)
        for e in graph.column_edges
    }
    assert ("ods_a", "amt", "dwd_union", "total_amt") in col_sources
    assert ("ods_b", "amt", "dwd_union", "total_amt") in col_sources
