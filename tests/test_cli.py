"""Integration tests for the `lh-doctor` CLI entrypoint."""

from __future__ import annotations

import json
from pathlib import Path

from lakehouse_doctor.cli import main


def _examples_dir() -> str:
    return str(Path(__file__).resolve().parents[1] / "examples" / "ecommerce_lakehouse")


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

    assert main(["impact", _examples_dir(), "--column", "ods_orders.pay_amount", "--format", "json"]) == 0
    imp_payload = json.loads(capsys.readouterr().out)
    assert imp_payload["total_affected"] == 3
