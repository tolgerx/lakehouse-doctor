"""Tests for file-level template preprocessing, SQL scanner, LH202/LH205, baseline, and incremental audit."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.cli import main
from lakehouse_doctor.config import load_config
from lakehouse_doctor.mcp_server import LakehouseMcpServer
from lakehouse_doctor.parser import parse_sql_text
from lakehouse_doctor.rules import run_audit, run_audit_with_report


def test_quoted_jinja_control_tags_and_dolphinscheduler_dates() -> None:
    source = """CREATE TABLE orders (id BIGINT, dt DATE) PARTITION BY RANGE(dt) ();
{% if env == 'prod' -%}
SELECT id FROM orders WHERE dt = $[yyyyMMdd-1];
{% elif env == '%} dev' %}
SELECT id FROM orders WHERE dt = $[add_months(yyyyMMdd, -1)];
{% else %}
SELECT ghost FROM orders WHERE dt = '$[yyyyMMdd-1]';
{% endif %}"""
    statements = parse_sql_text(source)
    diagnostics, coverage = run_audit_with_report(statements, build_catalog(statements))
    assert coverage.complete
    assert not {d.rule_id for d in diagnostics} & {"LH001", "LH202", "LH203", "LH211"}
    assert [(d.rule_id, d.line) for d in diagnostics if d.rule_id == "LH210"] == [("LH210", 7)]

    loop = """SELECT 1
{% for col in ['a', 'b'] %} , {{ col }} {% endfor %};"""
    statements = parse_sql_text(loop)
    _, coverage = run_audit_with_report(statements, build_catalog(statements))
    assert not coverage.complete
    assert any(c["rule_id"] == "TEMPLATE" and c["line"] == 2 for c in coverage.indeterminate_checks)

    for empty_template in ("{% for name in ['x'] %}{% endfor %}", "{% if flag %}"):
        statements = parse_sql_text(empty_template)
        _, coverage = run_audit_with_report(statements, build_catalog(statements))
        assert not coverage.complete
        assert coverage.indeterminate_checks[0]["line"] == 1

    quoted = "SELECT '{% for ignored %}' /* {% macro ignored() %} */;"
    statements = parse_sql_text(quoted)
    _, coverage = run_audit_with_report(statements, build_catalog(statements))
    assert coverage.complete

    scheduled_insert = (
        "CREATE TABLE dates (ds DATE);"
        "INSERT INTO dates(ds) SELECT $[yyyyMMdd-1];"
        "INSERT INTO dates(ds) SELECT '$[add_months(yyyyMMdd, -1)]';"
    )
    statements = parse_sql_text(scheduled_insert)
    assert not any(
        d.rule_id in {"LH001", "LH211"} for d in run_audit(statements, build_catalog(statements))
    )


def test_since_reaudits_transitive_ctas_and_deleted_ddl(tmp_path: Path, capsys) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout

    def write(name: str, sql: str) -> None:
        (tmp_path / name).write_text(sql, encoding="utf-8")

    write("00_orders.sql", "CREATE TABLE dw.orders (amount VARCHAR(20));")
    write("01_first.sql", "USE dw; CREATE TABLE first_stage AS SELECT amount FROM orders;")
    write("02_second.sql", "CREATE TABLE dw.second_stage AS SELECT amount FROM dw.first_stage;")
    write("03_report.sql", "SELECT amount FROM dw.second_stage WHERE amount = 'paid';")
    write("04_unrelated.sql", "SELECT 1;")
    git("init")
    git("add", ".")
    git("-c", "user.name=Tester", "-c", "user.email=test@example.com", "commit", "-m", "base")
    base = git("rev-parse", "HEAD").strip()

    args = ["audit", str(tmp_path), "--since", base, "--format", "json", "--fail-on", "none"]
    write("00_orders.sql", "CREATE TABLE dw.orders (amount BIGINT);")
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["coverage"]["files_scanned"] == 4
    assert any(
        d["rule_id"] == "LH203" and d["file_path"] == "03_report.sql" for d in report["diagnostics"]
    )

    git("rm", "-f", "00_orders.sql")  # Remove the modified fixture from the temporary repository.
    assert main([*args, "--strict-coverage"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["coverage"]["files_scanned"] == 3
    assert "orders" in report["coverage"]["missing_tables"]
    assert report["coverage"]["complete"] is False

    write("00_orders.sql", "CREATE TABLE dw.renamed_orders (amount VARCHAR(20));")
    git("add", "00_orders.sql")
    assert main([*args, "--strict-coverage"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["coverage"]["files_scanned"] == 4
    assert "orders" in report["coverage"]["missing_tables"]


def test_baseline_does_not_hide_same_snippet_for_new_table(tmp_path: Path, capsys) -> None:
    sql = tmp_path / "queries.sql"
    baseline = tmp_path / "baseline.json"
    ddl = "CREATE TABLE old_orders (id BIGINT);\nCREATE TABLE new_orders (id BIGINT);\n"
    sql.write_text(ddl + "SELECT\n    *\nFROM old_orders;\n", encoding="utf-8")
    args = ["audit", str(tmp_path), "--fail-on", "none", "--format", "json"]
    assert main([*args, "--write-baseline", str(baseline)]) == 0
    capsys.readouterr()

    sql.write_text(ddl + "SELECT\n    *\nFROM new_orders;\n", encoding="utf-8")
    assert main([*args, "--baseline", str(baseline)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert any(d["rule_id"] == "LH204" and d["sql_snippet"] == "*" for d in report["diagnostics"])

    old_fingerprint = hashlib.sha256(b"LH204|queries.sql|*").hexdigest()[:16]
    baseline.write_text(
        json.dumps({"version": 1, "fingerprints": [old_fingerprint]}), encoding="utf-8"
    )
    assert main([*args, "--baseline", str(baseline)]) == 0
    captured = capsys.readouterr()
    assert "baseline v1" in captured.err
    assert json.loads(captured.out)["coverage"]["baseline_filtered_count"] == 0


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

    # No bogus LH001 on {% endif %}, else-branch ghost_else IS audited across branches, $$ string kept intact
    assert not any(d.rule_id == "LH001" for d in diags)
    assert "ghost_else" in cov.missing_tables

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
    assert "LH202" in {
        d.rule_id
        for d in run_audit(
            parse_sql_text("SELECT id FROM ods_a WHERE dt = '2026-12-01' OR 1=1;"), cat
        )
    }

    # Disjunction where all branches constrain dt -> clean
    assert "LH202" not in {
        d.rule_id
        for d in run_audit(
            parse_sql_text("SELECT id FROM ods_a WHERE dt = '2026-12-01' OR dt = '2026-12-02';"),
            cat,
        )
    }

    # Bare join equijoin a.dt = b.dt without literal/param -> flags both
    bare_join = run_audit(
        parse_sql_text("SELECT a.id FROM ods_a a JOIN ods_b b ON a.id = b.id AND a.dt = b.dt;"), cat
    )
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
    assert "LH204" not in {
        d.rule_id for d in run_audit(cte_stmts, build_catalog(cte_stmts), config=cfg)
    }


def test_incremental_changed_files_since_baseline_sarif_out_and_ai_json(
    tmp_path: Path, capsys
) -> None:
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
    subprocess.run(
        ["git", "config", "user.email", "ci@example.com"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(["git", "config", "user.name", "CI"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

    # Create baseline on existing code, then introduce one changed file with a new issue
    baseline_file = repo / ".lh-baseline.json"
    assert (
        main(["audit", str(sql_dir), "--write-baseline", str(baseline_file), "--fail-on", "none"])
        == 0
    )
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
    subprocess.run(
        ["git", "add", "sql/03_pr_change.sql"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(["git", "commit", "-m", "pr"], cwd=repo, check=True, capture_output=True)
    assert (
        main(["audit", str(sql_dir), "--since", "HEAD~1", "--format", "json", "--fail-on", "none"])
        == 0
    )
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
    pr_stmts = parse_sql_files(tmp_path, use_cache=False, ddl_only_except={"dml/target.sql"})
    assert all(s.file_path != "dml/unrelated_bad.sql" for s in pr_stmts)
    pr_cat = build_catalog(pr_stmts)
    pr_diags, _ = run_audit_with_report(
        pr_stmts, pr_cat, file_count=1, target_files={"dml/target.sql"}
    )

    assert len(pr_cat.tables) == len(full_cat.tables)
    assert [(d.rule_id, d.file_path, d.line) for d in pr_diags] == [
        (d.rule_id, d.file_path, d.line) for d in full_diags
    ]


def test_dropped_jinja_branch_baseline_counter_select_star_union_and_ddl_since(
    tmp_path: Path, capsys
) -> None:
    from lakehouse_doctor.catalog import build_catalog
    from lakehouse_doctor.cli import main
    from lakehouse_doctor.parser import parse_sql_text
    from lakehouse_doctor.rules import run_audit_with_report

    # 1. Jinja conditional branches are ALL audited; bad {% else %} triggers real LH202 CRITICAL
    jinja_bad_sql = """
    CREATE TABLE dwd_wide (
        order_id BIGINT COMMENT 'id',
        dt DATE COMMENT 'dt'
    ) DUPLICATE KEY(order_id) COMMENT 'wide' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(order_id) BUCKETS 4;

    SELECT order_id FROM dwd_wide
    {% if flag %} WHERE dt = '2026-12-01' {% else %} WHERE dt IS NULL {% endif %};
    """
    j_stmts = parse_sql_text(jinja_bad_sql)
    j_diags, j_cov = run_audit_with_report(j_stmts, build_catalog(j_stmts))
    assert j_cov.templated_statements >= 1
    assert any(d.rule_id == "LH202" for d in j_diags)

    jinja_good_sql = """
    CREATE TABLE dwd_wide (
        order_id BIGINT COMMENT 'id',
        dt DATE COMMENT 'dt'
    ) DUPLICATE KEY(order_id) COMMENT 'wide' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(order_id) BUCKETS 4;

    SELECT order_id FROM dwd_wide
    {% if flag %} WHERE dt = '2026-12-01' {% else %} WHERE dt = '2026-12-02' {% endif %};
    """
    jg_stmts = parse_sql_text(jinja_good_sql)
    jg_diags, jg_cov = run_audit_with_report(jg_stmts, build_catalog(jg_stmts))
    assert jg_diags == []
    assert jg_cov.complete is True

    # Unsupported {% for %} loop and >16 branch truncation mark TEMPLATE indeterminate + fail under --strict-coverage
    strict_f = tmp_path / "strict_loop.sql"
    strict_f.write_text(
        """
        CREATE TABLE t_ok (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
        DUPLICATE KEY(id) COMMENT 'ok' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;

        SELECT id FROM t_ok WHERE dt = '2026-12-01'
        {% for x in cols %} AND id = 1 {% endfor %};
        """,
        encoding="utf-8",
    )
    assert main(["audit", str(strict_f), "--fail-on", "none"]) == 0
    capsys.readouterr()
    assert (
        main(["audit", str(strict_f), "--format", "json", "--strict-coverage", "--fail-on", "none"])
        == 1
    )
    strict_payload = json.loads(capsys.readouterr().out)
    assert strict_payload["coverage"]["complete"] is False
    assert any(
        c.get("rule_id") == "TEMPLATE" for c in strict_payload["coverage"]["indeterminate_checks"]
    )

    # >16 branch combinations (5 sequential if/else = 32) hits cap cleanly & flags indeterminate
    cap_sql = (
        "CREATE TABLE t_cap (id BIGINT, dt DATE) DUPLICATE KEY(id) PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;\n"
        "SELECT id FROM t_cap WHERE dt = '2026-12-01'\n"
        + "\n".join(
            f"{{% if f{k} %}} AND id > {k} {{% else %}} AND id >= {k} {{% endif %}}"
            for k in range(5)
        )
        + ";\n"
    )
    cap_stmts = parse_sql_text(cap_sql)
    _, cap_cov = run_audit_with_report(cap_stmts, build_catalog(cap_stmts))
    assert cap_cov.complete is False
    assert any(c.get("rule_id") == "TEMPLATE" for c in cap_cov.indeterminate_checks)

    # 2. Known-source SELECT * column overflow & UNION ALL multi-branch validation in LH211
    star_union_sql = """
    CREATE TABLE dws_agg (
        user_id BIGINT COMMENT 'u',
        total DECIMAL(12, 2) COMMENT 't',
        dt DATE COMMENT 'dt'
    ) DUPLICATE KEY(user_id) COMMENT 'agg' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(user_id) BUCKETS 4;

    CREATE TABLE dwd_src (
        order_id BIGINT COMMENT 'o',
        user_id BIGINT COMMENT 'u',
        pay_amount DECIMAL(12, 2) COMMENT 'p',
        dt DATE COMMENT 'dt'
    ) DUPLICATE KEY(order_id) COMMENT 'src' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(order_id) BUCKETS 4;

    INSERT INTO dws_agg SELECT * FROM dwd_src WHERE dt = '2026-12-01';

    INSERT INTO dws_agg
    SELECT user_id, pay_amount, dt FROM dwd_src WHERE dt = '2026-12-01'
    UNION ALL
    SELECT * FROM dwd_src WHERE dt = '2026-12-02';
    """
    su_stmts = parse_sql_text(star_union_sql)
    su_diags, _ = run_audit_with_report(su_stmts, build_catalog(su_stmts))
    lh211_diags = [d for d in su_diags if d.rule_id == "LH211"]
    assert len(lh211_diags) == 2
    assert any("UNION branch #2" in d.message for d in lh211_diags)

    # 3. Baseline multiset preserves duplicate counts (new duplicate finding is NOT swallowed)
    dup_dir = tmp_path / "dup"
    dup_dir.mkdir()
    dup_sql = dup_dir / "q.sql"
    dup_sql.write_text("SELECT 1 ORDER BY 1;\n", encoding="utf-8")
    bl_path = tmp_path / "dup_bl.json"
    assert main(["audit", str(dup_dir), "--write-baseline", str(bl_path), "--fail-on", "none"]) == 0
    capsys.readouterr()

    dup_sql.write_text("SELECT 1 ORDER BY 1;\nSELECT 1 ORDER BY 1;\n", encoding="utf-8")
    assert (
        main(
            [
                "audit",
                str(dup_dir),
                "--baseline",
                str(bl_path),
                "--format",
                "json",
                "--fail-on",
                "none",
            ]
        )
        == 0
    )
    dup_out = json.loads(capsys.readouterr().out)
    assert dup_out["coverage"]["baseline_filtered_count"] == 1
    assert dup_out["summary"]["total"] == 1

    # 4. Incremental --since detects Chinese filenames & expands DDL changes to downstream queries
    repo = tmp_path / "inc_repo"
    repo.mkdir()
    ddl_f = repo / "orders.sql"
    report_f = repo / "report.sql"
    ddl_f.write_text(
        "CREATE TABLE orders (id BIGINT COMMENT 'id', amount DECIMAL(10, 2) COMMENT 'amt', dt DATE COMMENT 'dt') "
        "DUPLICATE KEY(id) COMMENT 'orders' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;\n",
        encoding="utf-8",
    )
    report_f.write_text(
        "SELECT o.amount FROM orders o WHERE o.dt = '2026-12-01';\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "ci@example.com"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(["git", "config", "user.name", "CI"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Rename column in DDL and also add a Chinese-named SQL file
    ddl_f.write_text(
        "CREATE TABLE orders (id BIGINT COMMENT 'id', total DECIMAL(10, 2) COMMENT 'total', dt DATE COMMENT 'dt') "
        "DUPLICATE KEY(id) COMMENT 'orders' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;\n",
        encoding="utf-8",
    )
    zh_f = repo / "报表.sql"
    zh_f.write_text("SELECT bad_zh_col FROM orders WHERE dt = '2026-12-01';\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "ddl rename and zh file"], cwd=repo, check=True, capture_output=True
    )

    assert (
        main(["audit", str(repo), "--since", "HEAD~1", "--format", "json", "--fail-on", "none"])
        == 0
    )
    inc_out = json.loads(capsys.readouterr().out)
    diag_files = {d["file_path"] for d in inc_out["diagnostics"]}
    assert "report.sql" in diag_files
    assert "报表.sql" in diag_files


def test_branch_variant_suppression_recorded_and_strict_coverage_fails(tmp_path, capsys):
    from lakehouse_doctor.catalog import build_catalog
    from lakehouse_doctor.cli import main
    from lakehouse_doctor.parser import parse_sql_text
    from lakehouse_doctor.rules import run_audit_with_report

    # Suppression placed exclusively inside {% else %} branch must NOT be silently dropped
    else_sql = """
    CREATE TABLE t_branch_supp (
        id BIGINT COMMENT 'id',
        dt DATE COMMENT 'dt'
    ) DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;

    {% if flag %}
    SELECT id FROM t_branch_supp WHERE dt = '2026-12-01';
    {% else %}
    SELECT id FROM t_branch_supp; -- lh-doctor: disable=LH202
    {% endif %}
    """
    sql_file = tmp_path / "else_supp.sql"
    sql_file.write_text(else_sql, encoding="utf-8")

    stmts = parse_sql_text(else_sql, file_path=str(sql_file))
    diags, cov = run_audit_with_report(stmts, build_catalog(stmts))
    assert diags == []
    assert cov.suppressed_count == 1
    assert cov.suppressed_by_rule == {"LH202": 1}
    assert cov.complete is False

    # Default audit returns 0, while --strict-coverage fails cleanly on suppressed else branch
    assert main(["audit", str(sql_file), "--fail-on", "none"]) == 0
    capsys.readouterr()
    assert (
        main(["audit", str(sql_file), "--strict-coverage", "--fail-on", "none", "--format", "json"])
        == 1
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["coverage"]["suppressed_count"] == 1
    assert payload["coverage"]["complete"] is False

    # Shared suppression spanning both primary and branch variant must not double-count
    shared_sql = """
    CREATE TABLE t_shared_supp (
        id BIGINT COMMENT 'id',
        dt DATE COMMENT 'dt'
    ) DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;

    -- lh-doctor: disable-next-line=LH202 -- reason: intentional backfill
    SELECT id FROM t_shared_supp WHERE {% if flag %} 1=1 {% else %} 2=2 {% endif %};
    """
    s_stmts = parse_sql_text(shared_sql)
    s_diags, s_cov = run_audit_with_report(s_stmts, build_catalog(s_stmts))
    assert s_diags == []
    assert s_cov.suppressed_count == 1
    assert s_cov.suppressed_by_rule == {"LH202": 1}
    assert s_cov.suppressed_without_reason == 0


def test_jinja_wrapped_ddl_catalog_and_divergent_branches():
    from lakehouse_doctor.catalog import build_catalog
    from lakehouse_doctor.parser import parse_sql_text
    from lakehouse_doctor.rules import run_audit_with_report

    # 1. Single-line conditional DDL with divergent schemas uses primary schema + flags TEMPLATE conflict
    divergent_single = """
    {% if prod %} CREATE TABLE t_div1 (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt', amt DECIMAL(18, 2) COMMENT 'amt') DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4; {% else %} CREATE TABLE t_div1 (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt') DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4; {% endif %}
    SELECT amt FROM t_div1 WHERE dt = '2026-12-01';
    """
    stmts1 = parse_sql_text(divergent_single)
    cat1 = build_catalog(stmts1)
    diags1, cov1 = run_audit_with_report(stmts1, cat1)
    assert cov1.catalog_tables == 1
    assert "t_div1" in cat1.tables
    assert set(cat1.tables["t_div1"].columns) == {"id", "dt", "amt"}
    assert not any(d.rule_id in {"LH001", "LH210"} for d in diags1)
    assert cov1.complete is False
    assert any(
        c.get("rule_id") == "TEMPLATE" and c.get("table") == "t_div1"
        for c in cov1.indeterminate_checks
    )

    # 2. Trailing semicolon after {% endif %}; and inline conditional column
    divergent_inline = """
    CREATE TABLE t_div2 (
        id BIGINT COMMENT 'id',
        dt DATE COMMENT 'dt'
        {% if prod %}, amt DECIMAL(18, 2) COMMENT 'amt'{% endif %}
    ) DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    SELECT amt FROM t_div2 WHERE dt = '2026-12-01';
    """
    stmts2 = parse_sql_text(divergent_inline)
    cat2 = build_catalog(stmts2)
    diags2, cov2 = run_audit_with_report(stmts2, cat2)
    assert cov2.catalog_tables == 1
    assert set(cat2.tables["t_div2"].columns) == {"id", "dt", "amt"}
    assert not any(d.rule_id in {"LH001", "LH210"} for d in diags2)
    assert cov2.complete is False
    assert any(
        c.get("rule_id") == "TEMPLATE" and c.get("table") == "t_div2"
        for c in cov2.indeterminate_checks
    )

    # 3. Same-schema conditional DDL (only properties differ) stays clean & complete=True
    same_schema = """
    {% if prod %}
    CREATE TABLE t_same (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt') DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4 PROPERTIES ("replication_num" = "3");
    {% else %}
    CREATE TABLE t_same (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt') DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4 PROPERTIES ("replication_num" = "1");
    {% endif %}
    SELECT id FROM t_same WHERE dt = '2026-12-01';
    """
    stmts3 = parse_sql_text(same_schema)
    cat3 = build_catalog(stmts3)
    diags3, cov3 = run_audit_with_report(stmts3, cat3)
    assert diags3 == []
    assert cov3.catalog_tables == 1
    assert cov3.complete is True
    assert cov3.indeterminate_checks == []


def test_schema_conflicts_surface_in_catalog_lineage_and_lh105_dedup(tmp_path, capsys):
    from lakehouse_doctor.catalog import build_catalog
    from lakehouse_doctor.cli import main
    from lakehouse_doctor.parser import parse_sql_text
    from lakehouse_doctor.rules import run_audit_with_report

    # Divergent multi-line DDL without comments: LH105 must fire once (not twice),
    # and indeterminate/catalog/lineage must list branch-only column `dev_flag`.
    sql_text = """
    {% if prod %}
    CREATE TABLE t_src (
        id BIGINT,
        dt DATE,
        amt DECIMAL(18, 2)
    ) DUPLICATE KEY(id) PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    {% else %}
    CREATE TABLE t_src (
        id BIGINT,
        dt DATE,
        dev_flag INT
    ) DUPLICATE KEY(id) PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    {% endif %}

    CREATE TABLE t_tgt (
        id BIGINT COMMENT 'id',
        amt DECIMAL(18, 2) COMMENT 'amt',
        dt DATE COMMENT 'dt'
    ) DUPLICATE KEY(id) COMMENT 'tgt' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;

    INSERT INTO t_tgt (id, amt, dt)
    SELECT id, amt, dt FROM t_src WHERE dt = '2026-12-01';
    """
    sql_file = tmp_path / "divergent_ddl.sql"
    sql_file.write_text(sql_text, encoding="utf-8")

    stmts = parse_sql_text(sql_text, file_path=str(sql_file))
    cat = build_catalog(stmts)
    diags, cov = run_audit_with_report(stmts, cat)
    lh105_diags = [d for d in diags if d.rule_id == "LH105"]
    assert len(lh105_diags) == 1
    assert not any(d.rule_id in {"LH001", "LH210"} for d in diags)
    assert cov.complete is False
    assert len(cov.indeterminate_checks) == 1
    conflict = cov.indeterminate_checks[0]
    assert conflict["table"] == "t_src"
    assert conflict["branch_only_columns"] == ["dev_flag"]
    assert conflict["primary_only_columns"] == ["amt"]
    assert "dev_flag" in conflict["reason"]

    # catalog JSON and text output both surface schema_conflicts
    capsys.readouterr()
    assert main(["catalog", str(sql_file), "--format", "json"]) == 0
    cat_json = json.loads(capsys.readouterr().out)
    assert len(cat_json["schema_conflicts"]) == 1
    assert cat_json["schema_conflicts"][0]["branch_only_columns"] == ["dev_flag"]

    assert main(["catalog", str(sql_file)]) == 0
    cat_text = capsys.readouterr().out
    assert "Schema Conflicts:" in cat_text
    assert "dev_flag" in cat_text

    # lineage JSON and text output both surface schema_conflicts in warnings
    assert main(["lineage", str(sql_file), "--format", "json"]) == 0
    lin_json = json.loads(capsys.readouterr().out)
    assert any(
        w.get("target_table") == "t_src" and w.get("branch_only_columns") == ["dev_flag"]
        for w in lin_json["warnings"]
    )

    assert main(["lineage", str(sql_file)]) == 0
    lin_text = capsys.readouterr().out
    assert "Lineage Warnings:" in lin_text
    assert "dev_flag" in lin_text

    # Distinct undocumented tables in the same file still emit one LH105 each
    two_tbl_sql = """
    CREATE TABLE t_a (id BIGINT, dt DATE) DUPLICATE KEY(id) PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    CREATE TABLE t_b (id BIGINT, dt DATE) DUPLICATE KEY(id) PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    """
    two_stmts = parse_sql_text(two_tbl_sql)
    two_diags, _ = run_audit_with_report(two_stmts, build_catalog(two_stmts))
    assert len([d for d in two_diags if d.rule_id == "LH105"]) == 2


def test_v1_hardening_duplicate_same_file_empty_changed_unresolved_star_and_profile_diff(
    tmp_path: Path, capsys
) -> None:
    from lakehouse_doctor.cli import main
    from lakehouse_doctor.formatters import format_profile_diff_text
    from lakehouse_doctor.lineage import build_lineage
    from lakehouse_doctor.parser import parse_sql_text
    from lakehouse_doctor.profile_analyzer import diff_profiles
    from lakehouse_doctor.rules import run_audit_with_report

    # 1. Same-file duplicate CREATE TABLE flags CATALOG conflict and marks coverage.complete=False
    dup_file = tmp_path / "dup_same_file.sql"
    dup_file.write_text(
        """
        CREATE TABLE dwd.t (id BIGINT COMMENT 'id') DUPLICATE KEY(id) COMMENT 't1' DISTRIBUTED BY HASH(id) BUCKETS 4;
        CREATE TABLE dwd.t (id VARCHAR(32) COMMENT 'id', b INT COMMENT 'b') DUPLICATE KEY(id) COMMENT 't2' DISTRIBUTED BY HASH(id) BUCKETS 4;
        SELECT id FROM dwd.t;
        """,
        encoding="utf-8",
    )
    stmts = parse_sql_text(dup_file.read_text(encoding="utf-8"), file_path="dup_same_file.sql")
    cat = build_catalog(stmts)
    assert len(cat.schema_conflicts) == 1
    assert cat.schema_conflicts[0]["rule_id"] == "CATALOG"
    assert cat.schema_conflicts[0]["source_files"] == ["dup_same_file.sql"]
    _, cov = run_audit_with_report(stmts, cat)
    assert cov.complete is False
    assert main(["audit", str(dup_file), "--strict-coverage", "--fail-on", "none"]) == 1
    capsys.readouterr()

    # 2. --changed-files with non-existent path returns rc=2; --since with 0 changed SQL avoids "All checks passed."
    assert (
        main(["audit", str(tmp_path), "--changed-files", "missing.sql", "--fail-on", "none"]) == 2
    )
    assert "matched no discovered .sql files" in capsys.readouterr().err

    git_repo = tmp_path / "empty_since"
    git_repo.mkdir()
    (git_repo / "q.sql").write_text("SELECT 1;\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=git_repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=git_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-m", "init"],
        cwd=git_repo,
        check=True,
        capture_output=True,
    )
    capsys.readouterr()
    assert main(["audit", str(git_repo), "--since", "HEAD", "--fail-on", "none"]) == 0
    empty_out = capsys.readouterr().out
    assert "No matching .sql files to audit." in empty_out
    assert "All checks passed" not in empty_out

    # 3. Unresolved SELECT * from unknown source emits explicit lineage warning
    star_stmts = parse_sql_text(
        "INSERT INTO dws.t SELECT * FROM ods.unknown_src;", file_path="star.sql"
    )
    star_graph = build_lineage(star_stmts, build_catalog(star_stmts))
    assert any(
        w.get("target_table") == "dws.t" and "SELECT *" in str(w.get("reason", ""))
        for w in star_graph.warnings
    )

    # 4. Non-comparable Profile Diff clears delta_total_ms & operator_diffs
    repo_root = Path(__file__).resolve().parents[1]
    doris_prof = (
        repo_root / "examples" / "profiles" / "doris_skewed_broadcast_join.txt"
    ).read_text(encoding="utf-8")
    sr_prof = (repo_root / "examples" / "profiles" / "starrocks_heavy_scan.txt").read_text(
        encoding="utf-8"
    )
    incompat = diff_profiles(doris_prof, sr_prof)
    assert incompat.comparable is False
    assert incompat.delta_total_ms is None
    assert incompat.speedup_ratio is None
    assert incompat.operator_diffs == []
    diff_txt = format_profile_diff_text(incompat)
    assert "NOT RELIABLY COMPARABLE" in diff_txt
    assert "delta: -" in diff_txt
