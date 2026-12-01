"""Tests for Doris and StarRocks Query Profile parsing, diagnosis, and HTML flame-tree."""

from __future__ import annotations

import json
import re
from pathlib import Path

from lakehouse_doctor.cli import main
from lakehouse_doctor.profile_analyzer import (
    analyze_profile,
    diff_profiles,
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


def test_lp008_lp009_spill_time_and_diff_profiles(tmp_path: Path, capsys) -> None:
    before_profile = """
    Query Profile:
      Summary:
        - Query ID: q-before-1
        - Total: 9s200ms
      Execution Profile:
        Fragment 0:
          Pipeline 0 (instance_num=8):
            HASH_JOIN_OPERATOR (id=4):
              - ExecTime: avg 600.000ms, max 5s400ms, min 200.000ms
              - BuildRows: sum 12.00M (12000000), avg 1.50M (1500000), max 3.00M (3000000)
              - ProbeRows: sum 800.00K (800000), avg 100.00K (100000), max 150.00K (150000)
              - PeakMemoryUsage: sum 4.00 GB, avg 512.00 MB, max 1.80 GB
              - SpillWriteTime: 450.000ms
            AGGREGATION_OPERATOR (id=6):
              - ExecTime: avg 1s100ms, max 1s400ms, min 900.000ms
              - RowsInput: sum 20.00M (20000000), avg 2.50M (2500000), max 2.80M (2800000)
              - RowsProduced: sum 18.50M (18500000), avg 2.31M (2312500), max 2.60M (2600000)
              - PeakMemoryUsage: sum 800.00 MB, avg 100.00 MB, max 120.00 MB
    """
    before_rep = analyze_profile(before_profile)
    before_rules = {f.rule_id for f in before_rep.findings}
    assert {"LP005", "LP008", "LP009"} <= before_rules
    lp005 = [f for f in before_rep.findings if f.rule_id == "LP005"]
    assert lp005[0].severity.value == "CRITICAL"

    after_profile = """
    Query Profile:
      Summary:
        - Query ID: q-after-2
        - Total: 1s800ms
      Execution Profile:
        Fragment 0:
          Pipeline 0 (instance_num=8):
            HASH_JOIN_OPERATOR (id=4):
              - ExecTime: avg 350.000ms, max 480.000ms, min 220.000ms
              - BuildRows: sum 800.00K (800000), avg 100.00K (100000), max 120.00K (120000)
              - ProbeRows: sum 12.00M (12000000), avg 1.50M (1500000), max 1.65M (1650000)
              - PeakMemoryUsage: sum 640.00 MB, avg 80.00 MB, max 96.00 MB
            AGGREGATION_OPERATOR (id=6):
              - ExecTime: avg 800.000ms, max 950.000ms, min 700.000ms
              - RowsInput: sum 20.00M (20000000), avg 2.50M (2500000), max 2.60M (2600000)
              - RowsProduced: sum 2.00M (2000000), avg 250.00K (250000), max 270.00K (270000)
              - PeakMemoryUsage: sum 400.00 MB, avg 50.00 MB, max 60.00 MB
    """
    diff = diff_profiles(before_profile, after_profile)
    assert diff.before_total_ms == 9200.0
    assert diff.after_total_ms == 1800.0
    assert diff.delta_total_ms == -7400.0
    assert diff.speedup_ratio == 5.11

    resolved_rules = {f.rule_id for f in diff.resolved_findings}
    assert {"LP005", "LP008", "LP009"} <= resolved_rules
    join_diff = next(d for d in diff.operator_diffs if d.name == "HASH_JOIN_OPERATOR")
    assert join_diff.status == "improved"

    f_before = tmp_path / "before.txt"
    f_after = tmp_path / "after.txt"
    f_before.write_text(before_profile, encoding="utf-8")
    f_after.write_text(after_profile, encoding="utf-8")

    assert main(["profile", str(f_before), "--diff", str(f_after)]) == 0
    diff_txt = capsys.readouterr().out
    assert "Query Profile Diff" in diff_txt
    assert "IMPROVED" in diff_txt
