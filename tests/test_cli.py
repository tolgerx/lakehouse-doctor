"""Integration tests for the `lh-doctor` CLI entrypoint."""

from __future__ import annotations

import json
from pathlib import Path

from lakehouse_doctor.cli import main


def _examples_dir() -> str:
    return str(Path(__file__).resolve().parents[1] / "examples" / "ecommerce_lakehouse")


def _profiles_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "examples" / "profiles"


def test_cli_audit_exit_codes_and_formats(capsys) -> None:
    # Default --fail-on critical returns 1 on ecommerce_lakehouse
    code = main(["audit", _examples_dir()])
    assert code == 1
    out = capsys.readouterr().out
    assert "LH203" in out
    assert "LH201" in out

    # JSON output with --fail-on none returns 0
    code_json = main(["audit", _examples_dir(), "--format", "json", "--fail-on", "none"])
    assert code_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["critical"] >= 3
    assert len(payload["diagnostics"]) >= 10

    # Valid SARIF 2.1.0 output
    code_sarif = main(["audit", _examples_dir(), "--format", "sarif", "--fail-on", "none"])
    assert code_sarif == 0
    sarif = json.loads(capsys.readouterr().out)
    assert sarif["version"] == "2.1.0"
    assert sarif["runs"][0]["tool"]["driver"]["name"] == "lakehouse-doctor"
    assert len(sarif["runs"][0]["results"]) >= 10


def test_cli_catalog_lineage_and_impact(tmp_path: Path, capsys) -> None:
    assert main(["catalog", _examples_dir(), "--format", "json"]) == 0
    cat_payload = json.loads(capsys.readouterr().out)
    assert cat_payload["table_count"] == 5

    html_out = tmp_path / "lineage.html"
    assert main(["lineage", _examples_dir(), "--format", "html", "--output", str(html_out)]) == 0
    capsys.readouterr()
    assert html_out.exists()
    assert "ods_orders" in html_out.read_text(encoding="utf-8")

    assert (
        main(["impact", _examples_dir(), "--column", "ods_orders.pay_amount", "--format", "json"])
        == 0
    )
    imp_payload = json.loads(capsys.readouterr().out)
    assert imp_payload["total_affected"] == 3


def test_cli_profile_and_dqc(tmp_path: Path, capsys) -> None:
    doris_profile = str(_profiles_dir() / "doris_skewed_broadcast_join.txt")

    assert main(["profile", doris_profile]) == 0
    prof_text = capsys.readouterr().out
    assert "LP001" in prof_text
    assert "HASH_JOIN_OPERATOR" in prof_text

    assert main(["profile", doris_profile, "--format", "ai-json"]) == 0
    ai_payload = json.loads(capsys.readouterr().out)
    assert ai_payload["engine"] == "doris"
    assert len(ai_payload["top_bottleneck_operators"]) == 5

    prof_html = tmp_path / "profile.html"
    assert main(["profile", doris_profile, "--format", "html", "--output", str(prof_html)]) == 0
    capsys.readouterr()
    assert prof_html.exists()
    assert "HASH_JOIN_OPERATOR" in prof_html.read_text(encoding="utf-8")

    assert main(["dqc", _examples_dir(), "--table", "dwd_order_detail", "--format", "json"]) == 0
    dqc_payload = json.loads(capsys.readouterr().out)
    assert dqc_payload["total_checks"] == 4

    dqc_sql_out = tmp_path / "dqc.sql"
    assert (
        main(["dqc", _examples_dir(), "--table", "dwd_order_detail", "--output", str(dqc_sql_out)])
        == 0
    )
    capsys.readouterr()
    assert dqc_sql_out.exists()
    assert "DQC_PK_UNIQUE_DWD_ORDER_DETAIL" in dqc_sql_out.read_text(encoding="utf-8")
