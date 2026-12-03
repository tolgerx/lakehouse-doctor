"""Tests for real StarRocks 3.3 / Doris profile metrics, exit codes, diff comparability, and ai-json budgets."""

from __future__ import annotations

import json
from pathlib import Path

from lakehouse_doctor.cli import main
from lakehouse_doctor.profile_analyzer import analyze_profile, diff_profiles


def test_starrocks_33_memory_counters_and_unparseable_exit_code(tmp_path: Path, capsys) -> None:
    sr33_profile = """
    Query:
      Summary:
        - Query ID: 8a2c11f4-91b2-11ef-8100-0242ac110002
        - Total: 4s200ms
      Execution Profile:
        Fragment 0:
          Pipeline (id=0):
            AGGREGATE_BLOCKING_SINK (plan_node_id=3):
              - OperatorTotalTime: 2s880ms
              - __MAX_OF_OperatorTotalTime: 2s950ms
              - __MIN_OF_OperatorTotalTime: 1s400ms
              - PushRowNum: 12.00M (12000000)
              - PullRowNum: 11.20M (11200000)
              - HashTableMemoryUsage: 2.10 GB
              - PushChunkNum: 3000
              - PullChunkNum: 2800
            OLAP_SCAN (plan_node_id=0):
              - Table: ods_orders
              - OperatorTotalTime: 850ms
              - CompressedBytesRead: 512.00 MB
              - BytesRead: 1.80 GB
    """
    rep = analyze_profile(sr33_profile)
    assert rep.coverage_dict()["recognized_format"] is True
    assert rep.coverage_dict()["metric_coverage_ratio"] > 0.75

    agg = next(op for op in rep.operators if op.name == "AGGREGATE_BLOCKING_SINK")
    assert agg.peak_mem_bytes.max_val is not None
    assert agg.peak_mem_bytes.max_val > 2.0 * (1024.0**3)
    assert any(f.rule_id == "LP005" for f in rep.findings)

    # Unparseable garbage profile must exit non-zero (2), never silent exit 0
    bad_file = tmp_path / "garbage.txt"
    bad_file.write_text("completely unrelated log output\nno operators here\n", encoding="utf-8")
    assert main(["profile", str(bad_file)]) == 2
    out = capsys.readouterr().out
    assert "could not be parsed" in out.lower()

    # Garbage input in --diff must also exit code 2
    repo_root = Path(__file__).resolve().parents[1]
    valid_file = repo_root / "examples" / "profiles" / "doris_skewed_broadcast_join.txt"
    assert main(["profile", str(valid_file), "--diff", str(bad_file)]) == 2
    capsys.readouterr()


def test_profile_diff_comparability_and_ai_json_budgets(tmp_path: Path, capsys) -> None:
    p_orders = """
    Query Profile:
      Summary:
        - Query ID: q-orders
        - Total: 4s000ms
      Execution Profile:
        Fragment 0:
          Pipeline 0 (instance_num=4):
            OLAP_SCAN_OPERATOR (id=0):
              - TableName: orders
              - ExecTime: avg 3s800ms, max 4s000ms, min 3s600ms
              - RowsRead: sum 50.00M (50000000), avg 12.50M (12500000), max 13.00M (13000000)
              - RowsReturned: sum 100.00K (100000), avg 25.00K (25000), max 26.00K (26000)
    """
    p_users = """
    Query Profile:
      Summary:
        - Query ID: q-users
        - Total: 1s000ms
      Execution Profile:
        Fragment 0:
          Pipeline 0 (instance_num=4):
            OLAP_SCAN_OPERATOR (id=0):
              - TableName: users
              - ExecTime: avg 900.000ms, max 1s000ms, min 800.000ms
    """
    diff_tables = diff_profiles(p_orders, p_users)
    assert diff_tables.comparable is False
    assert diff_tables.speedup_ratio is None
    assert diff_tables.delta_total_ms is None
    assert diff_tables.resolved_findings == []
    assert diff_tables.new_findings == []
    assert any("No overlapping operators" in w for w in diff_tables.comparability_warnings)
    assert diff_tables.operator_diffs == []

    diff_garbage = diff_profiles(p_orders, "not a query profile at all\njust noise")
    assert diff_garbage.comparable is False
    assert diff_garbage.resolved_findings == []
    assert diff_garbage.after_coverage["recognized_format"] is False

    repo_root = Path(__file__).resolve().parents[1]
    raw_doris = (repo_root / "examples" / "profiles" / "doris_skewed_broadcast_join.txt").read_text(
        encoding="utf-8"
    )
    tuned = (
        repo_root / "examples" / "profiles" / "doris_skewed_broadcast_join_tuned.txt"
    ).read_text(encoding="utf-8")
    report = analyze_profile(raw_doris)
    ai_default = report.to_ai_summary_dict()
    assert ai_default["compression_stats"]["summary_chars"] < report.raw_char_count
    assert ai_default["compression_stats"]["compression_ratio"] > 0

    ai_tight = report.to_ai_summary_dict(max_chars=900)
    assert len(json.dumps(ai_tight, ensure_ascii=False, separators=(",", ":"))) <= 900
    assert ai_tight["compression_stats"]["truncated"] is True

    f1 = tmp_path / "b.txt"
    f2 = tmp_path / "a.txt"
    f1.write_text(raw_doris, encoding="utf-8")
    f2.write_text(tuned, encoding="utf-8")
    assert main(["profile", str(f1), "--diff", str(f2), "--format", "json"]) == 0
    full_diff_out = capsys.readouterr().out
    assert main(["profile", str(f1), "--diff", str(f2), "--format", "ai-json"]) == 0
    ai_diff_out = capsys.readouterr().out
    assert ai_diff_out != full_diff_out
    assert len(ai_diff_out) < len(full_diff_out)

    diff_tight = diff_profiles(raw_doris, tuned).to_ai_summary_dict(max_chars=650)
    assert len(json.dumps(diff_tight, ensure_ascii=False, separators=(",", ":"))) <= 650
