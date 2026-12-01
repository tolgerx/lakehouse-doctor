"""Tests for Doris and StarRocks Query Profile parsing, diagnosis, and HTML flame-tree."""

from __future__ import annotations

import json
import re
from pathlib import Path

from lakehouse_doctor.profile_analyzer import (
    analyze_profile,
    parse_bytes,
    parse_count,
    parse_duration_ms,
)
from lakehouse_doctor.profile_html import render_profile_html


def test_unit_parsers() -> None:
    assert parse_duration_ms("14s820ms") == 14820.0
    assert parse_duration_ms("1h2m3s") == 3_723_000.0
    assert parse_duration_ms("950.000ms") == 950.0
    assert abs(parse_duration_ms("250us") - 0.25) < 1e-6

    assert parse_bytes("512.00 KB") == 512.0 * 1024.0
    assert parse_bytes("2.00 MB") == 2.0 * 1024.0**2
    assert parse_bytes("1.50 GB") == 1.5 * 1024.0**3

    assert parse_count("84.50M (84500000)") == 84_500_000.0
    assert parse_count("750.00K") == 750_000.0
    assert parse_count("1.20B") == 1_200_000_000.0


def test_doris_skewed_broadcast_profile_rules_lp001_to_lp006() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    text = (repo_root / "examples" / "profiles" / "doris_skewed_broadcast_join.txt").read_text(
        encoding="utf-8"
    )
    report = analyze_profile(text)

    assert report.engine == "doris"
    assert report.total_time_ms == 14820.0
    assert len(report.operators) == 5

    rule_ids = {f.rule_id for f in report.findings}
    assert {"LP001", "LP002", "LP003", "LP004", "LP005", "LP006"} <= rule_ids

    join_op = next(op for op in report.operators if op.name == "HASH_JOIN_OPERATOR")
    assert join_op.distribution == "BROADCAST"
    assert round(join_op.time_skew_ratio, 1) == 7.9
    assert round(join_op.row_skew_ratio, 1) == 8.7

    ai_summary = report.to_ai_summary_dict()
    assert "compression_stats" in ai_summary
    assert len(ai_summary["top_bottleneck_operators"]) == 5


def test_starrocks_heavy_scan_profile_and_spill() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    text = (repo_root / "examples" / "profiles" / "starrocks_heavy_scan.txt").read_text(
        encoding="utf-8"
    )
    report = analyze_profile(text)
    assert report.engine == "starrocks"
    assert report.total_time_ms == 8400.0
    rule_ids = {f.rule_id for f in report.findings}
    assert "LP002" in rule_ids
    assert "LP003" in rule_ids

    # Verify spill triggers LP005 CRITICAL
    spill_profile = """
    Query Profile:
      Summary:
        - Total: 5s000ms
      Execution Profile:
        Fragment 0:
          Pipeline 0 (instance_num=4):
            AGGREGATION_OPERATOR (id=1):
              - ExecTime: avg 4s000ms, max 4s500ms, min 3s500ms
              - PeakMemoryUsage: sum 4.00 GB, avg 1.00 GB, max 1.20 GB, min 800.00 MB
              - SpillWriteBytes: 256.00 MB
    """
    spill_report = analyze_profile(spill_profile)
    lp005 = [f for f in spill_report.findings if f.rule_id == "LP005"]
    assert lp005 and lp005[0].severity.value == "CRITICAL"


def test_profile_html_zero_cdn_and_embedded_json() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    text = (repo_root / "examples" / "profiles" / "doris_skewed_broadcast_join.txt").read_text(
        encoding="utf-8"
    )
    report = analyze_profile(text)
    html = render_profile_html(report)

    assert "<!DOCTYPE html>" in html
    assert not re.search(r"<script[^>]+src=['\"]https?://", html, re.IGNORECASE)
    assert not re.search(r"<link[^>]+href=['\"]https?://", html, re.IGNORECASE)

    match = re.search(r"const REPORT = (\{.*?\});", html, re.DOTALL)
    assert match is not None
    payload = json.loads(match.group(1).replace("<\\/", "</"))
    assert payload["query_id"] == "9f4c2b8a-7e11-4d3a-9c52-88a1e72b1104"
    assert payload["finding_count"] == 6


def test_doris_pipelinex_merged_profile_and_lp007() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    text = (repo_root / "examples" / "profiles" / "doris_pipelinex_merged.txt").read_text(
        encoding="utf-8"
    )
    report = analyze_profile(text)

    # Must parse ONLY MergedProfile's 5 operators (ignoring duplicate Execution Profile instances)
    assert report.engine == "doris"
    assert len(report.operators) == 5

    scan_op = next(op for op in report.operators if op.name == "OLAP_SCAN_OPERATOR")
    assert scan_op.table_name == "dwd_order_detail"
    assert scan_op.wait_time_ms.max_val == 7100.0

    join_op = next(op for op in report.operators if op.name == "HASH_JOIN_OPERATOR")
    assert join_op.distribution == "BROADCAST"

    rule_ids = {f.rule_id for f in report.findings}
    assert {"LP001", "LP002", "LP003", "LP004", "LP005", "LP006", "LP007"} <= rule_ids


def test_starrocks_3x_max_of_and_unique_metrics() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    text = (repo_root / "examples" / "profiles" / "starrocks_3x_skewed.txt").read_text(
        encoding="utf-8"
    )
    report = analyze_profile(text)

    assert report.engine == "starrocks"
    assert len(report.operators) == 2

    agg_op = next(op for op in report.operators if op.name == "AGGREGATE")
    assert agg_op.exec_time_ms.avg_val == 850.0
    assert agg_op.exec_time_ms.max_val == 6400.0
    assert round(agg_op.time_skew_ratio, 1) == 7.5

    scan_op = next(op for op in report.operators if op.name == "OLAP_SCAN")
    assert scan_op.table_name == "dwd_order_detail"
    assert scan_op.scan_selectivity is not None

    rule_ids = {f.rule_id for f in report.findings}
    assert {"LP001", "LP002", "LP003", "LP005"} <= rule_ids
