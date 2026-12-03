"""Tests for cross-file table/column lineage, CTEs, UNION ALL, and impact analysis."""

from __future__ import annotations

import json
from pathlib import Path

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.cli import main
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

    downstream = analyze_impact(
        graph, "ods_orders", target_column="pay_amount", direction="downstream"
    )
    paths = {" -> ".join(n.path) for n in downstream.affected}
    assert "ods_orders.pay_amount -> dwd_order_detail.pay_amount" in paths
    assert (
        "ods_orders.pay_amount -> dwd_order_detail.pay_amount -> dws_user_order_1d.total_gmv"
        in paths
    )
    assert (
        "ods_orders.pay_amount -> dwd_order_detail.pay_amount -> dws_user_order_1d.total_gmv -> ads_gmv_dashboard.total_gmv"
        in paths
    )

    upstream = analyze_impact(
        graph, "ads_gmv_dashboard", target_column="total_gmv", direction="upstream"
    )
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


def test_view_passthrough_edge_types_and_cli_upstream(tmp_path: Path, capsys) -> None:
    sql = """
    CREATE TABLE ods_orders (
        order_id BIGINT,
        user_id BIGINT,
        pay_amount DECIMAL(18, 2),
        status VARCHAR(32),
        dt DATE
    )
    DUPLICATE KEY(order_id)
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(order_id) BUCKETS 4;

    CREATE VIEW dwd_paid_orders_v AS
    SELECT
        order_id,
        user_id,
        pay_amount * 1.0 AS net_amount
    FROM ods_orders
    WHERE status = 'PAID';

    CREATE TABLE dws_user_paid (
        order_id BIGINT,
        user_id BIGINT,
        net_amount DECIMAL(18, 2)
    )
    DUPLICATE KEY(order_id)
    DISTRIBUTED BY HASH(order_id) BUCKETS 4;

    INSERT INTO dws_user_paid
    SELECT * FROM dwd_paid_orders_v;
    """
    sql_file = tmp_path / "pipeline.sql"
    sql_file.write_text(sql, encoding="utf-8")

    stmts = parse_sql_text(sql, file_path="pipeline.sql")
    catalog = build_catalog(stmts)
    graph = build_lineage(stmts, catalog)

    assert "dwd_paid_orders_v" in graph.views
    graph_dict = graph.to_dict()
    view_node = next(n for n in graph_dict["nodes"] if n["id"] == "dwd_paid_orders_v")
    assert view_node["is_view"] is True

    # SELECT * FROM view must expand through virtual schema resolution
    edge_map = {
        (e.source_table, e.source_column, e.target_table, e.target_column): e.edge_type
        for e in graph.column_edges
    }
    assert edge_map[("ods_orders", "order_id", "dwd_paid_orders_v", "order_id")] == "DIRECT"
    assert edge_map[("ods_orders", "pay_amount", "dwd_paid_orders_v", "net_amount")] == "DERIVED"
    assert edge_map[("ods_orders", "status", "dwd_paid_orders_v", "<filter>")] == "FILTER"
    assert edge_map[("dwd_paid_orders_v", "order_id", "dws_user_paid", "order_id")] == "DIRECT"

    # FILTER leaf appears in downstream impact on ods_orders.status without over-traversing
    status_imp = analyze_impact(graph, "ods_orders", target_column="status", direction="downstream")
    assert len(status_imp.affected) == 1
    assert status_imp.affected[0].table == "dwd_paid_orders_v"
    assert status_imp.affected[0].column == "<filter>"
    assert status_imp.affected[0].edge_type == "FILTER"
    assert status_imp.affected[0].is_view is True

    mermaid = to_mermaid(graph)
    assert '(["dwd_paid_orders_v (VIEW)"])' in mermaid

    # CLI --upstream shortcut
    code = main(
        [
            "impact",
            str(sql_file),
            "--column",
            "dws_user_paid.net_amount",
            "--upstream",
            "--format",
            "json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["direction"] == "upstream"
    assert {f"{n['table']}.{n['column']}" for n in payload["affected"]} == {
        "dwd_paid_orders_v.net_amount",
        "ods_orders.pay_amount",
    }
