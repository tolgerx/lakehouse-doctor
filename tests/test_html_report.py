"""Tests for self-contained single-file HTML lineage visualization."""

from __future__ import annotations

import json
import re
from pathlib import Path

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.html_report import render_lineage_html
from lakehouse_doctor.lineage import build_lineage
from lakehouse_doctor.parser import parse_sql_files


def test_html_report_is_self_contained_and_embeds_graph_json() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    stmts = parse_sql_files(repo_root / "examples" / "ecommerce_lakehouse")
    catalog = build_catalog(stmts)
    graph = build_lineage(stmts, catalog)

    html = render_lineage_html(graph)
    assert "<!DOCTYPE html>" in html
    # Zero external CDN dependencies
    assert not re.search(r"<script[^>]+src=['\"]https?://", html, re.IGNORECASE)
    assert not re.search(r"<link[^>]+href=['\"]https?://", html, re.IGNORECASE)

    match = re.search(r"const GRAPH_DATA = (\{.*?\});", html, re.DOTALL)
    assert match is not None
    payload = json.loads(match.group(1).replace("<\\/", "</"))
    node_ids = {n["id"] for n in payload["nodes"]}
    assert {
        "ods_orders",
        "ods_users",
        "dwd_order_detail",
        "dws_user_order_1d",
        "ads_gmv_dashboard",
    } <= node_ids
    assert len(payload["column_edges"]) >= 10
