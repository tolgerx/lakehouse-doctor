"""Tests for file-level template preprocessing, SQL scanner, LH202/LH205, baseline, and incremental audit."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.cli import main
from lakehouse_doctor.config import load_config
from lakehouse_doctor.mcp_server import LakehouseMcpServer
from lakehouse_doctor.parser import parse_sql_text
from lakehouse_doctor.rules import run_audit, run_audit_with_report


def test_cross_statement_jinja_mysql_hash_comments_and_dollar_strings() -> None:
    sql = """-- leading comment
# MySQL hash comment with semicolon; ignored cleanly
CREATE TABLE t1 (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
DUPLICATE KEY(id) COMMENT 't1' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;

CREATE TABLE t2 (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
DUPLICATE KEY(id) COMMENT 't2' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;

{% if use_t1 %}
INSERT INTO t1
SELECT id, dt FROM t1 WHERE dt = #{biz_date};
{% else %}
INSERT INTO t2 (id, dt)
SELECT id, dt FROM ghost_else WHERE dt = '2026-12-01';
{% endif %}

SELECT $$text;with;semicolons$$ AS tag, id FROM t1 WHERE dt = '2026-12-01';
"""
    stmts = parse_sql_text(sql)
    cat = build_catalog(stmts)
    diags, cov = run_audit_with_report(stmts, cat, file_count=1)

    # No bogus LH001 on {% endif %}, else-branch ghost_else excluded, $$ string kept intact
    assert not any(d.rule_id == "LH001" for d in diags)
    assert "ghost_else" not in cov.missing_tables

    # LH205 points strictly to the `INSERT INTO t1` line inside the `{% if %}` block (line 10)
    lh205 = [d for d in diags if d.rule_id == "LH205"]
    assert len(lh205) == 1
    assert lh205[0].line == 10


def test_lh202_boolean_equivalence_and_indeterminate_template_predicate() -> None:
    ddl = """
    CREATE TABLE ods_a (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 'a' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    CREATE TABLE ods_b (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 'b' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    """
    cat = build_catalog(parse_sql_text(ddl))

    # OR 1=1 tautology -> LH202
    assert "LH202" in {d.rule_id for d in run_audit(parse_sql_text("SELECT id FROM ods_a WHERE dt = '2026-12-01' OR 1=1;"), cat)}

    # Disjunction where all branches constrain dt -> clean
    assert "LH202" not in {
        d.rule_id for d in run_audit(parse_sql_text("SELECT id FROM ods_a WHERE dt = '2026-12-01' OR dt = '2026-12-02';"), cat)
    }

    # Bare join equijoin a.dt = b.dt without literal/param -> flags both
    bare_join = run_audit(parse_sql_text("SELECT a.id FROM ods_a a JOIN ods_b b ON a.id = b.id AND a.dt = b.dt;"), cat)
    assert len([d for d in bare_join if d.rule_id == "LH202"]) == 2

    # Equijoin + literal filter -> clean via transitive propagation
    assert "LH202" not in {
        d.rule_id
        for d in run_audit(
            parse_sql_text(
                "SELECT a.id FROM ods_a a JOIN ods_b b ON a.id = b.id AND a.dt = b.dt WHERE a.dt = '2026-12-01';"
            ),
            cat,
        )
    }

    # Dynamic WHERE ${where_cond} -> downgraded to indeterminate instead of false CRITICAL
    dyn_stmts = parse_sql_text("SELECT id FROM ods_a WHERE ${where_cond};")
    dyn_diags, dyn_cov = run_audit_with_report(dyn_stmts, cat, file_count=1)
    assert not any(d.rule_id == "LH202" for d in dyn_diags)
    assert len(dyn_cov.indeterminate_checks) == 1
    assert dyn_cov.indeterminate_checks[0]["rule_id"] == "LH202"
    assert dyn_cov.complete is False


def test_lh205_statement_set_line_suppressions_reason_and_cte_star_config(tmp_path: Path) -> None:
    sql = """
    CREATE TABLE t_src (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 's' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;

    EXECUTE STATEMENT SET BEGIN
    INSERT INTO t_src
    SELECT id, dt FROM t_src WHERE dt = '2026-12-01';

    -- lh-doctor: disable=LH204 -- reason: staging pass-through CTE
    WITH c AS (SELECT * FROM t_src WHERE dt = '2026-12-01')
    SELECT id FROM c;

    SELECT * FROM t_src WHERE dt = '2026-12-01'; -- noqa: LH204
    """
    stmts = parse_sql_text(sql)
    cat = build_catalog(stmts)
    diags, cov = run_audit_with_report(stmts, cat, file_count=1)

    lh205 = [d for d in diags if d.rule_id == "LH205"]
    assert len(lh205) == 1
    assert "INSERT INTO" in sql.splitlines()[lh205[0].line - 1]

    assert cov.suppressed_count == 2
    assert cov.suppressed_by_rule == {"LH204": 2}
    assert cov.suppressed_without_reason == 1
    reasons = [item["reason"] for item in cov.suppressed_findings]
    assert "staging pass-through CTE" in reasons
    assert None in reasons

    cfg_path = tmp_path / ".lh-doctor.toml"
    cfg_path.write_text("[audit]\nallow_cte_select_star = true\n", encoding="utf-8")
    cfg = load_config(config_path=cfg_path)
    cte_sql = """
    CREATE TABLE t_s (id BIGINT, dt DATE) DUPLICATE KEY(id) PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    WITH c AS (SELECT * FROM t_s WHERE dt = '2026-12-01')
    SELECT id FROM c;
    """
    cte_stmts = parse_sql_text(cte_sql)
    assert "LH204" not in {d.rule_id for d in run_audit(cte_stmts, build_catalog(cte_stmts), config=cfg)}


def test_incremental_changed_files_since_baseline_sarif_out_and_ai_json(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    sql_dir = repo / "sql"
    sql_dir.mkdir(parents=True)

    (sql_dir / "01_ddl.sql").write_text(
        "CREATE TABLE ods_a (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt') "
        "DUPLICATE KEY(id) COMMENT 'a' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;\n",
        encoding="utf-8",
    )
    (sql_dir / "02_existing_bad.sql").write_text(
        "SELECT * FROM ods_a WHERE dt = '2026-12-01';\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "CI"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

    # Create baseline on existing code, then introduce one changed file with a new issue
    baseline_file = repo / ".lh-baseline.json"
    assert main(["audit", str(sql_dir), "--write-baseline", str(baseline_file), "--fail-on", "none"]) == 0
    capsys.readouterr()

    (sql_dir / "03_pr_change.sql").write_text(
        "SELECT bad_col FROM ods_a;\n",
        encoding="utf-8",
    )

    sarif_out = repo / "out.sarif"
    assert (
        main(
            [
                "audit",
                str(sql_dir),
                "--changed-files",
                "03_pr_change.sql",
                "--baseline",
                str(baseline_file),
                "--format",
                "ai-json",
                "--sarif-out",
                str(sarif_out),
                "--fail-on",
                "none",
            ]
        )
        == 0
    )
    ai_payload = json.loads(capsys.readouterr().out)
    assert ai_payload["summary"]["files_scanned"] == 1
    assert {"LH202", "LH210"} <= set(ai_payload["summary"]["by_rule"])
    assert "LH204" not in ai_payload["summary"]["by_rule"]
    assert sarif_out.is_file()
    sarif = json.loads(sarif_out.read_text(encoding="utf-8"))
    assert "auditCoverage" in sarif["runs"][0]["properties"]

    # Commit PR change and verify `--since HEAD~1` picks up only the changed file
    subprocess.run(["git", "add", "sql/03_pr_change.sql"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "pr"], cwd=repo, check=True, capture_output=True)
    assert main(["audit", str(sql_dir), "--since", "HEAD~1", "--format", "json", "--fail-on", "none"]) == 0
    since_payload = json.loads(capsys.readouterr().out)
    assert since_payload["coverage"]["files_scanned"] == 1
    assert all(d["file_path"] == "03_pr_change.sql" for d in since_payload["diagnostics"])

    # Text coverage caveat when missing tables / suppressions exist but diagnostics == []
    cov_only = tmp_path / "cov_only.sql"
    cov_only.write_text(
        "CREATE TABLE t1 (id BIGINT COMMENT 'id') DUPLICATE KEY(id) COMMENT 't' DISTRIBUTED BY HASH(id) BUCKETS 4;\n"
        "SELECT * FROM t1; -- noqa: LH204 -- reason: intentionally all\n",
        encoding="utf-8",
    )
    assert main(["audit", str(cov_only), "--fail-on", "none"]) == 0
    txt = capsys.readouterr().out
    assert "suppressed=1" in txt
    assert "coverage is incomplete" in txt.lower()

    server = LakehouseMcpServer()
    mcp_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "audit_sql", "arguments": {"path": str(cov_only)}},
        }
    )
    mcp_data = json.loads(mcp_resp["result"]["content"][0]["text"])
    assert mcp_data["coverage"]["suppressed_without_reason"] == 0


def test_ddl_only_except_skips_unrelated_dml_while_preserving_catalog_and_findings(
    tmp_path: Path,
) -> None:
    from lakehouse_doctor.cache import clear_parse_cache
    from lakehouse_doctor.catalog import build_catalog
    from lakehouse_doctor.parser import parse_sql_files
    from lakehouse_doctor.rules import run_audit_with_report

    ddl_dir = tmp_path / "ddl"
    dml_dir = tmp_path / "dml"
    ddl_dir.mkdir()
    dml_dir.mkdir()

    (ddl_dir / "ods_orders.sql").write_text(
        "CREATE TABLE ods_orders (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt') "
        "DUPLICATE KEY(id) COMMENT 'orders' PARTITION BY RANGE(dt) () "
        "DISTRIBUTED BY HASH(id) BUCKETS 4;\n",
        encoding="utf-8",
    )
    (dml_dir / "unrelated_bad.sql").write_text(
        "SELECT unknown_col FROM ods_orders;\n",
        encoding="utf-8",
    )
    (dml_dir / "target.sql").write_text(
        "SELECT missing_col FROM ods_orders;\n",
        encoding="utf-8",
    )

    clear_parse_cache()
    full_stmts = parse_sql_files(tmp_path, use_cache=False)
    full_cat = build_catalog(full_stmts)
    full_diags, _ = run_audit_with_report(
        full_stmts, full_cat, file_count=1, target_files={"dml/target.sql"}
    )

    clear_parse_cache()
    pr_stmts = parse_sql_files(
        tmp_path, use_cache=False, ddl_only_except={"dml/target.sql"}
    )
    assert all(s.file_path != "dml/unrelated_bad.sql" for s in pr_stmts)
    pr_cat = build_catalog(pr_stmts)
    pr_diags, _ = run_audit_with_report(
        pr_stmts, pr_cat, file_count=1, target_files={"dml/target.sql"}
    )

    assert len(pr_cat.tables) == len(full_cat.tables)
    assert [(d.rule_id, d.file_path, d.line) for d in pr_diags] == [
        (d.rule_id, d.file_path, d.line) for d in full_diags
    ]
