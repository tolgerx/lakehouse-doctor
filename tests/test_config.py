"""Tests for project-level `.lh-doctor.toml` configuration and `lh-doctor init`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lakehouse_doctor.cli import main
from lakehouse_doctor.config import CONFIG_FILENAME, DoctorConfig, load_config
from lakehouse_doctor.mcp_server import LakehouseMcpServer
from lakehouse_doctor.models import Severity
from lakehouse_doctor.profile_analyzer import analyze_profile


def test_default_config_and_auto_discovery(tmp_path: Path) -> None:
    default_cfg = load_config(target=tmp_path)
    assert isinstance(default_cfg, DoctorConfig)
    assert default_cfg.audit.max_buckets == 64
    assert default_cfg.config_file is None

    # Auto-discover `.lh-doctor.toml` from parent directory
    sub = tmp_path / "sql" / "dwd"
    sub.mkdir(parents=True)
    sql_file = sub / "job.sql"
    sql_file.write_text("SELECT 1;", encoding="utf-8")

    cfg_path = tmp_path / CONFIG_FILENAME
    cfg_path.write_text(
        '[general]\nfail_on = "warning"\ndate_var = "${ds}"\n[audit]\nignore = ["lh105"]\nmax_buckets = 128\n',
        encoding="utf-8",
    )

    loaded = load_config(target=sql_file)
    assert loaded.fail_on == "warning"
    assert loaded.date_var == "${ds}"
    assert loaded.audit.ignore == {"LH105"}
    assert loaded.audit.max_buckets == 128
    assert loaded.config_file == cfg_path.as_posix()

    with pytest.raises(FileNotFoundError):
        load_config(config_path=tmp_path / "missing.toml")


def test_config_ignore_thresholds_severity_and_exclude(tmp_path: Path, capsys) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(
        """
[general]
fail_on = "none"

[audit]
ignore = ["LH105"]
max_buckets = 128
partition_columns = ["p_day"]
exclude = ["scratch/*"]

[audit.severity]
LH204 = "CRITICAL"
""",
        encoding="utf-8",
    )

    ddl_dir = tmp_path / "ddl"
    dml_dir = tmp_path / "dml"
    scratch_dir = tmp_path / "scratch"
    ddl_dir.mkdir()
    dml_dir.mkdir()
    scratch_dir.mkdir()

    # BUCKETS 128 should pass when max_buckets = 128; LH105 ignored
    (ddl_dir / "t.sql").write_text(
        "CREATE TABLE dwd_x (id BIGINT, p_day DATE) DUPLICATE KEY(id) "
        "PARTITION BY RANGE(p_day) () DISTRIBUTED BY HASH(id) BUCKETS 128;",
        encoding="utf-8",
    )
    # SELECT * upgraded to CRITICAL; unknown table using custom partition `p_day` triggers LH201
    (dml_dir / "q.sql").write_text(
        "SELECT * FROM ext_tbl WHERE DATE_FORMAT(p_day, '%Y-%m') = '2026-12';",
        encoding="utf-8",
    )
    # Excluded directory should be completely skipped
    (scratch_dir / "bad.sql").write_text(
        "SELECT * FROM ext_tbl CROSS JOIN ext_tbl2;",
        encoding="utf-8",
    )

    # fail_on = "none" from config -> exit code 0 even with CRITICAL findings
    code = main(["audit", str(tmp_path), "--format", "json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["files_scanned"] == 2  # scratch/bad.sql excluded

    by_rule = {d["rule_id"]: d["severity"] for d in payload["diagnostics"]}
    assert "LH102" not in by_rule
    assert "LH105" not in by_rule
    assert "LH206" not in by_rule
    assert by_rule["LH204"] == "CRITICAL"
    assert by_rule["LH201"] == "CRITICAL"

    # Explicit CLI --fail-on critical overrides config's fail_on = "none"
    assert main(["audit", str(tmp_path), "--fail-on", "critical", "--format", "json"]) == 1
    capsys.readouterr()

    # MCP server also honors `.lh-doctor.toml` automatically
    srv = LakehouseMcpServer()
    resp = srv.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "audit_sql", "arguments": {"path": str(tmp_path)}},
        }
    )
    mcp_data = json.loads(resp["result"]["content"][0]["text"])
    assert mcp_data["summary"]["files_scanned"] == 2
    assert any(
        d["rule_id"] == "LH204" and d["severity"] == Severity.CRITICAL.value
        for d in mcp_data["diagnostics"]
    )


def test_profile_config_thresholds_and_init_command(tmp_path: Path, capsys) -> None:
    assert main(["init", str(tmp_path)]) == 0
    capsys.readouterr()
    cfg_file = tmp_path / CONFIG_FILENAME
    assert cfg_file.is_file()

    # Refuses overwrite without --force
    assert main(["init", str(tmp_path)]) == 2
    capsys.readouterr()

    # Overwrites cleanly with --force
    assert main(["init", str(tmp_path), "--force"]) == 0
    capsys.readouterr()

    # Custom profile thresholds suppress LP001/LP005/LP006 when raised/ignored
    cfg_file.write_text(
        """
[audit]
ignore = ["LP006"]

[profile]
skew_ratio_threshold = 10.0
max_peak_memory_gb = 4.0
wait_stall_ms = 10000.0
""",
        encoding="utf-8",
    )
    cfg = load_config(config_path=cfg_file)
    repo_root = Path(__file__).resolve().parents[1]
    prof_text = (repo_root / "examples" / "profiles" / "doris_pipelinex_merged.txt").read_text(
        encoding="utf-8"
    )
    report = analyze_profile(prof_text, config=cfg)
    rule_ids = {f.rule_id for f in report.findings}
    assert "LP001" not in rule_ids
    assert "LP005" not in rule_ids
    assert "LP006" not in rule_ids
    assert "LP007" not in rule_ids
