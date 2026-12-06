"""Regression tests for lineage, audit, profile, and transport hardening."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace

import pytest

from lakehouse_doctor import (
    build_catalog,
    build_lineage,
    cache,
    cli,
    formatters,
    mcp_server,
    online,
    parse_sql_text,
    parser,
    run_audit,
)
from lakehouse_doctor.cache import diagnostic_fingerprint
from lakehouse_doctor.config import load_config
from lakehouse_doctor.dqc import generate_dqc
from lakehouse_doctor.html_report import render_lineage_html
from lakehouse_doctor.models import Diagnostic, OperatorNode, ProfileReport, Severity
from lakehouse_doctor.profile_analyzer import analyze_profile, diff_profiles
from lakehouse_doctor.profile_html import render_profile_html

_PROFILE = """StarRocks Query Profile:
Summary:
  - Total: 100ms
Fragment 0:
  Pipeline 0 (instance_num=8):
    OLAP_SCAN (plan_node_id=1):
      CommonMetrics:
        - OperatorTotalTime: 20ms
      UniqueMetrics:
        - RawRowsRead: 100000000
        - __MAX_OF_RawRowsRead: 80000000
        - PullRowNum: 0
        - OlapScanner:
          - TotalTime: 9s
"""
_BASE_DDL = """
CREATE TABLE ods_a (id BIGINT, dt DATE) PARTITION BY RANGE(dt) ();
CREATE TABLE ods_b (id BIGINT, dt DATE) PARTITION BY RANGE(dt) ();
CREATE TABLE sink (id BIGINT, dt DATE) PARTITION BY RANGE(dt) ();
"""


def _edges(graph):
    return {
        (edge.source_table, edge.source_column, edge.target_table, edge.target_column)
        for edge in graph.column_edges if edge.target_column != "<filter>"
    }


def test_long_cte_chain_attributes_only_reachable_sources() -> None:
    ctes = ["c0 AS (SELECT id AS k FROM ods_a)", "unused AS (SELECT id FROM ods_b WHERE dt IS NOT NULL)"]
    ctes.extend(f"c{i} AS (SELECT k FROM c{i - 1})" for i in range(1, 17))
    sql = f"CREATE VIEW result AS WITH {', '.join(ctes)} SELECT k AS out_id FROM c16;"
    stmts = parse_sql_text(_BASE_DDL + sql)
    catalog = build_catalog(stmts)
    start = perf_counter()
    graph = build_lineage(stmts, catalog)
    assert perf_counter() - start < 0.3
    assert len(graph.column_edges) == 1
    assert _edges(graph) == {("ods_a", "id", "result", "out_id")}
    assert {(edge.source, edge.target) for edge in graph.table_edges} == {("ods_a", "result")}


@pytest.mark.parametrize("operation", ["INTERSECT", "EXCEPT"])
def test_set_operation_and_insert_lineage(operation: str) -> None:
    stmts = parse_sql_text(
        _BASE_DDL + f"""
        WITH c AS (SELECT id FROM ods_a) INSERT INTO sink (id) SELECT id FROM c;
        WITH c AS (SELECT id FROM ods_b)
        INSERT OVERWRITE TABLE sink PARTITION (dt='2026-12-07') SELECT id FROM c;
        CREATE VIEW compared AS SELECT id FROM ods_a {operation} SELECT id FROM ods_b;
        """
    )
    catalog = build_catalog(stmts)
    assert _edges(build_lineage(stmts, catalog)) == {
        (source, "id", target, "id")
        for source in ("ods_a", "ods_b") for target in ("sink", "compared")
    }
    assert "LH212" not in {diag.rule_id for diag in run_audit(stmts, catalog)}


def test_profile_row_skew_scanner_time_zero_selectivity_and_diff() -> None:
    report = analyze_profile(_PROFILE)
    scan, = report.operators
    assert scan.rows_read.max_val == 80_000_000
    assert scan.row_skew_ratio == pytest.approx(6.4)
    assert scan.exec_time_ms.max_val == 20
    assert scan.scan_selectivity == 0
    findings = {finding.rule_id: finding.message for finding in report.findings}
    assert "6.4x row skew" in findings["LP001"]
    assert "0.00%" in findings["LP003"]

    delta, = diff_profiles(_PROFILE.replace("20ms", "0ms"), _PROFILE).operator_diffs
    assert (delta.before_ms, delta.after_ms, delta.delta_ms, delta.status) == (0, 20, 20, "regressed")
    assert delta.delta_pct is None


def test_ctas_alter_template_namespace_and_suppressions() -> None:
    sql = """USE CATALOG ${cat};
USE dw;
CREATE TABLE ods_a (id BIGINT, tags ARRAY<STRING>, dt DATE) PARTITION BY RANGE(dt) ();
create table copied as select id from ods_a;
create table aliased as select a.id as copied_id, a.tags from ods_a a;
ALTER TABLE ods_a ADD PARTITION p1 VALUES LESS THAN ('2026-12-07');
ALTER TABLE ods_a DROP PARTITION IF EXISTS (p1);
-- lh-doctor: disable=LH203 reason: legacy
SELECT id FROM ods_a WHERE id = 'x';
/*+ SET_VAR(query_timeout=30) */ SELECT id FROM ods_a;
SELECT id FROM ods_a WHERE id = 'x';
"""
    stmts = parse_sql_text(sql)
    catalog = build_catalog(stmts)
    schemas = {schema.full_name: list(schema.columns) for schema in catalog.all_tables()}
    assert schemas == {
        "dw.ods_a": ["id", "tags", "dt"], "dw.copied": ["id"], "dw.aliased": ["copied_id", "tags"],
    }
    assert all(stmt.default_catalog is None for stmt in stmts)
    assert stmts[6].parse_error is None
    assert stmts[7].suppressions.statement_reasons[9]["LH203"] == "legacy"
    assert stmts[8].sanitized_sql.startswith("/*+ SET_VAR(query_timeout=30) */")
    assert [d.line for d in run_audit(stmts, catalog) if d.rule_id == "LH203"] == [11]


@pytest.mark.parametrize(("sql", "rule"), [
    ("SELECT id FROM ods_a QUALIFY ROW_NUMBER() OVER (ORDER BY id) = 1", "LH210"),
    ("SELECT ROW_NUMBER() OVER (ORDER BY id) AS rn FROM ods_a QUALIFY rn = 1", "LH210"),
    ("SELECT ods_a.id FROM ods_a NATURAL JOIN ods_b", "LH206"),
    ("SELECT id FROM ods_a WHERE EXISTS (SELECT * FROM ods_b)", "LH204"),
])
def test_valid_query_forms_avoid_false_positives(sql: str, rule: str) -> None:
    stmts = parse_sql_text(_BASE_DDL + sql)
    rules = {diag.rule_id for diag in run_audit(stmts, build_catalog(stmts))}
    assert {"LH001", rule}.isdisjoint(rules)


def test_left_join_on_filter_does_not_prune_preserved_table() -> None:
    stmts = parse_sql_text(
        _BASE_DDL + """
        SELECT a.id FROM ods_a a LEFT JOIN ods_b b
        ON a.id = b.id AND a.dt = '2026-12-07' AND b.dt = '2026-12-07';
        """
    )
    finding, = [d for d in run_audit(stmts, build_catalog(stmts)) if d.rule_id == "LH202"]
    assert "`ods_a`" in finding.message


def _mcp_call(server, tool: str, **arguments):
    return server.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    })


def _payload(result):
    assert not result["result"]["isError"], result
    return json.loads(result["result"]["content"][0]["text"])


def test_dqc_null_safe_metrics_without_lineage(tmp_path, monkeypatch, capsys) -> None:
    sql = "CREATE TABLE t (id BIGINT NOT NULL, totalGMVAmount DECIMAL(12,2));"
    path = tmp_path / "dqc.sql"
    path.write_text(sql, encoding="utf-8")
    catalog = build_catalog(parse_sql_text(sql))
    generated = generate_dqc(catalog, graph=None).to_sql()
    assert "COALESCE(SUM(CASE WHEN id IS NULL THEN 1 ELSE 0 END), 0)" in generated
    assert "COALESCE(SUM(CASE WHEN totalGMVAmount < 0 THEN 1 ELSE 0 END), 0)" in generated

    def unexpected_lineage(*args):
        pytest.fail("DQC invoked lineage")

    monkeypatch.setattr("lakehouse_doctor.lineage.build_lineage", unexpected_lineage)
    monkeypatch.setattr(mcp_server, "build_lineage", unexpected_lineage)
    assert cli.main(["dqc", str(path)]) == 0
    assert capsys.readouterr().out == generated
    payload = _payload(_mcp_call(mcp_server.LakehouseMcpServer(), "generate_dqc", path=str(path)))
    assert payload["sql"] == generated


@pytest.mark.parametrize(("text", "field"), [
    ('[general]\nfail_on="warn"', "fail_on"),
    ('[general]\ndialect="postgres"', "dialect"),
    ('[audit]\nexclude="legacy/*"', "exclude"),
    ('[audit]\nignore="LH105"', "ignore"),
    ('[audit]\nmax_buckets=true', "max_buckets"),
    ('[audit]\nmax_buckets=0', "max_buckets"),
    ('[audit]\nstrict_coverage="false"', "strict_coverage"),
    ('[audit]\nallow_cte_select_star=1', "allow_cte_select_star"),
    ('[profile]\nskew_ratio_threshold=nan', "skew_ratio_threshold"),
    ('[profile]\nmax_peak_memory_gb=inf', "max_peak_memory_gb"),
    ('[profile]\nwait_stall_ms=-1', "wait_stall_ms"),
    ('audit=false', "audit"),
    ('[audit]\nseverity=[]', "severity"),
])
def test_config_rejects_invalid_values(tmp_path, text: str, field: str) -> None:
    path = tmp_path / ".lh-doctor.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=field):
        load_config(config_path=path)


def test_config_bom_and_directory(tmp_path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[general]\ndialect="DORIS"', encoding="utf-8-sig")
    assert load_config(config_path=path).dialect == "doris"
    with pytest.raises(FileNotFoundError):
        load_config(config_path=tmp_path)


def test_html_json_round_trip_and_dom_sinks_escape_sql_text() -> None:
    hostile = 'ARRAY<STRING> <!-- <script></script><img src=x onerror=alert(1)>'
    stmts = parse_sql_text("CREATE TABLE t (tags ARRAY<STRING>);")
    catalog = build_catalog(stmts)
    catalog.get("t").comment = hostile
    graph = build_lineage(stmts, catalog)
    lineage = render_lineage_html(graph, title="__GRAPH_JSON__ <unsafe>")
    profile = render_profile_html(
        ProfileReport(sql_statement=hostile, parse_warnings=[hostile]),
        title="__REPORT_JSON__ <unsafe>",
    )
    for html, label, variable in (
        (lineage, "GRAPH", "GRAPH_DATA"), (profile, "REPORT", "REPORT")
    ):
        assert f"<title>__{label}_JSON__ &lt;unsafe&gt;</title>" in html
        assert "<!--" not in html
        assert html.count("</script>") == 1
        assert r"<\/script>" in html
        assert "function escapeHtml(value)" in html
        embedded = html.split(f"const {variable} = ", 1)[1].split(";\n", 1)[0]
        payload = json.loads(embedded)
        if label == "GRAPH":
            assert payload["nodes"][0]["columns"][0]["data_type"] == "ARRAY<STRING>"
            assert payload["nodes"][0]["comment"] == hostile
        else:
            assert payload["sql_statement"] == hostile
            assert payload["coverage"]["warnings"] == [hostile]
    for field in ("c.data_type", "c.comment", "node.id", "e.transform", "e.file_path"):
        assert "${escapeHtml(" + field + ")}" in lineage
    for field in ("REPORT.sql_statement", "op.name", "f.message", "warning"):
        assert "${escapeHtml(" + field + ")}" in profile


def test_rich_literals_and_sarif_identifiers() -> None:
    diag = Diagnostic(
        rule_id="LH203", severity=Severity.CRITICAL, title="Type [red] mismatch",
        message="Check arr[0] and $[yyyyMMdd]", suggestion="CAST the value",
        file_path="some dir/a#b[dim].sql", line=4,
    )
    output = formatters.format_audit_text([diag], file_count=1, table_count=0)
    assert diag.file_path in output and diag.title in output
    assert diag.message in output
    profile = ProfileReport(
        sql_statement="SELECT arr[0], '[red]', '$[yyyyMMdd]'",
        operators=[OperatorNode("SCAN", table_name="[dim]")],
    )
    text = formatters.format_profile_text(profile)
    assert profile.sql_statement in text and "SCAN [[dim]]" in text
    assert formatters._fmt_ms(-5200) == "-5.20s"
    result, = json.loads(formatters.format_audit_sarif([diag]))["runs"][0]["results"]
    assert result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] == (
        "some%20dir/a%23b%5Bdim%5D.sql"
    )
    assert result["partialFingerprints"] == {"lakehouseDoctor/v1": diagnostic_fingerprint(diag)}
    audit = json.loads(formatters.format_audit_json([diag], 1, 0, statement_count=3))
    assert audit["summary"]["statements_scanned"] == 3


def test_mcp_short_read_header_order_and_invalid_requests() -> None:
    class ShortReads(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            return super().read(min(size, 5))

    def frame(body: bytes) -> bytes:
        return f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body

    bodies = [
        b'{',
        b'{"id":1,"method":"ping","params":[]}',
        b'{"id":2,"method":"tools/call","params":{"name":"audit_sql","arguments":""}}',
        b'{"id":null,"method":"ping"}',
        b'{"method":"notifications/initialized"}',
        b'{"id":3,"method":"ping"}',
    ]
    result = io.BytesIO()
    mcp_server.serve_stdio(ShortReads(b"".join(frame(body) for body in bodies)), result)
    result.seek(0)
    replies = []
    while header := result.readline():
        assert header.startswith(b"Content-Length: ")
        assert result.readline() == b"\r\n"
        replies.append(json.loads(result.read(int(header.split(b":")[1]))))
    assert [reply["error"]["code"] for reply in replies[:-1]] == [-32700, -32602, -32602, -32600]
    assert replies[-1] == {"jsonrpc": "2.0", "id": 3, "result": {}}


def test_mcp_argument_validation_inline_boundary_and_online_redaction(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("LH_DOCTOR_DSN", raising=False)
    server = mcp_server.LakehouseMcpServer()
    for field, value in (("max_findings", True), ("max_findings", -1), ("changed_files", "t.sql")):
        reply = _mcp_call(server, "audit_sql", sql="SELECT 1", **{field: value})
        assert reply["result"]["isError"]
        assert field in reply["result"]["content"][0]["text"]
    assert _mcp_call(server, "analyze_profile", compact=1)["error"]["code"] == -32602
    reply = _mcp_call(server, "trace_impact", path=str(tmp_path), direction="sideways")
    assert "direction" in reply["result"]["content"][0]["text"]
    args = {"sql": "SELECT id FROM t", "ddl_context": "CREATE TABLE t (id BIGINT) -- trailing ;"}
    assert _payload(_mcp_call(server, "audit_sql", **args))["summary"]["statements_scanned"] == 2

    def connection_error(dsn):
        raise RuntimeError(f"Could not connect using {dsn} and password very-secret")

    monkeypatch.setattr(online, "fetch_online_catalog", connection_error)
    reply = _mcp_call(
        server, "inspect_catalog", sql="CREATE TABLE t (id INT);",
        dsn="mysql://ro:very-secret@host/db",
    )
    assert reply["result"]["isError"]
    message = reply["result"]["content"][0]["text"]
    assert "mysql://ro:***@host/db" in message and "very-secret" not in message


def test_mcp_lru_and_lazy_lineage(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LH_DOCTOR_NO_CACHE", "1")
    real_lineage = mcp_server.build_lineage
    calls = []

    def count_lineage(stmts, catalog):
        calls.append(stmts)
        return real_lineage(stmts, catalog)

    monkeypatch.setattr(mcp_server, "build_lineage", count_lineage)
    server = mcp_server.LakehouseMcpServer()
    files = [tmp_path / f"{i}.sql" for i in range(33)]
    for path in files[:32]:
        path.write_text("CREATE VIEW v AS SELECT id FROM base;", encoding="utf-8")
        _payload(_mcp_call(server, "inspect_catalog", path=str(path)))
    assert not calls
    for _ in range(2):
        _payload(_mcp_call(server, "trace_impact", path=str(files[0]), table="base"))
    assert len(calls) == 1
    files[-1].write_text("SELECT 1", encoding="utf-8")
    _payload(_mcp_call(server, "inspect_catalog", path=str(files[-1])))
    cached_paths = {key[0] for key in server._project_cache}
    assert len(cached_paths) == 32
    assert str(files[0]) in cached_paths and str(files[1]) not in cached_paths


def test_disk_parse_cache_hit_and_mtime_invalidation(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("LH_DOCTOR_NO_CACHE", raising=False)
    monkeypatch.setenv("LH_DOCTOR_CACHE_DIR", str(tmp_path / "cache"))
    path = tmp_path / "cached.sql"
    path.write_text("SELECT 1;", encoding="utf-8")
    real_parse = parser.parse_sql_text
    calls = []

    def count_parse(*args, **kwargs):
        calls.append(args[0])
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(parser, "parse_sql_text", count_parse)
    parser.parse_sql_files(path)
    assert list((tmp_path / "cache").glob("*.pkl"))
    cache._PARSE_CACHE.clear()
    assert parser.parse_sql_files(path)[0].sql == "SELECT 1"
    assert calls == ["SELECT 1;"]
    old = path.stat()
    path.write_text("SELECT 2;", encoding="utf-8")
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns + 2_000_000_000))
    cache._PARSE_CACHE.clear()
    assert parser.parse_sql_files(path)[0].sql == "SELECT 2"
    assert calls == ["SELECT 1;", "SELECT 2;"]


def test_cli_baseline_and_single_sarif_render(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.delenv("LH_DOCTOR_DSN", raising=False)
    path = tmp_path / "t.sql"
    path.write_text("SELECT * FROM t;", encoding="utf-8")
    baseline = tmp_path / "baseline.json"
    output = tmp_path / "audit.sarif"
    args = ["audit", str(path), "--fail-on", "none"]
    assert cli.main([*args, "--write-baseline", str(baseline)]) == 0
    original = json.loads(baseline.read_text(encoding="utf-8"))
    capsys.readouterr()

    real_format = formatters.format_audit_sarif
    calls = []

    def count_sarif(*args, **kwargs):
        calls.append(args[0])
        return real_format(*args, **kwargs)

    monkeypatch.setattr(formatters, "format_audit_sarif", count_sarif)
    assert cli.main([
        *args, "--baseline", str(baseline), "--write-baseline", str(baseline),
        "--format", "sarif", "--sarif-out", str(output),
    ]) == 0
    assert len(calls) == 1 and not calls[0]
    assert capsys.readouterr().out.strip() == output.read_text(encoding="utf-8")
    assert json.loads(baseline.read_text(encoding="utf-8")) == original


def test_cli_validates_arguments_before_expensive_work(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("LH_DOCTOR_DSN", raising=False)
    assert cli.main(["audit", "missing.sql", "--explain"]) == 2
    assert "requires" in capsys.readouterr().err
    assert cli.main(["profile", "missing.txt", "--diff", "second.txt", "--format", "html"]) == 2
    assert "--diff" in capsys.readouterr().err
    file = tmp_path / "a.sql"
    file.write_text("SELECT 1;", encoding="utf-8")
    for column in ("a.", ".b"):
        assert cli.main(["impact", str(file), "--column", column]) == 2
        assert "TABLE.COLUMN" in capsys.readouterr().err
    assert cli.main(["init", str(file)]) == 2
    assert "Error creating config" in capsys.readouterr().err


def test_since_selects_untracked_uppercase_sql_and_skips_submodule(tmp_path, monkeypatch):
    (tmp_path / "Added.SQL").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "submodule.sql").mkdir()
    calls = []

    def git_command(cmd, **kwargs):
        calls.append(cmd)
        result = {
            "rev-parse": (str(tmp_path) if "--show-toplevel" in cmd else "tree"),
            "diff": ":160000 160000 old new M\0submodule.sql\0",
            "ls-files": "Added.SQL\0",
        }[cmd[1]]
        return SimpleNamespace(returncode=0, stdout=result, stderr="")

    monkeypatch.setattr(cli.subprocess, "run", git_command)
    assert cli._resolve_target_files(tmp_path, None, "HEAD", None) == ({"Added.SQL"}, {}, set())
    assert any(cmd[1:3] == ["ls-files", "-z"] and "--others" in cmd for cmd in calls)
    assert parser.discover_sql_files(tmp_path) == [tmp_path / "Added.SQL"]
    assert not cli._contains_ddl_change("SELECT REPLACE(col, '; DROP TABLE t', '') FROM t;")
    assert cli._contains_ddl_change("USE db; /* comment */ DROP TABLE IF EXISTS t;")


@pytest.mark.parametrize(("arguments", "forbidden"), [
    (["--help"], "sqlglot"),
    (["--version"], "sqlglot"),
    (["init", "config"], "sqlglot"),
    (["profile", "profile", "--format", "text"], "sqlglot"),
    (["profile", "profile", "--format", "ai-json"], "rich"),
    (["audit", "audit.sql", "--format", "json"], "rich"),
    (["audit", "audit.sql", "--format", "sarif"], "rich"),
])
def test_cli_cold_start_import_boundaries(tmp_path, arguments, forbidden):
    (tmp_path / "profile").write_text(_PROFILE, encoding="utf-8")
    (tmp_path / "audit.sql").write_text("SELECT 1;", encoding="utf-8")
    src = Path(__file__).resolve().parents[1] / "src"
    code = """import sys
sys.path.insert(0, sys.argv[1])
from lakehouse_doctor.cli import main
try:
    code = main(sys.argv[3:])
except SystemExit as exc:
    code = exc.code
assert sys.argv[2] not in sys.modules, sys.argv[2]
raise SystemExit(code)
"""
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code, str(src), forbidden, *arguments],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_incremental_online_backfill_and_ddl_expansion(tmp_path, monkeypatch, capsys):
    ddl = tmp_path / "ddl.sql"
    ddl.write_text("USE db; CREATE TABLE t (id BIGINT);", encoding="utf-8")
    (tmp_path / "reader.sql").write_text(
        "USE db; CREATE VIEW reader AS SELECT id FROM t;", encoding="utf-8"
    )
    seen = []

    def backfill(dsn, statements, catalog, target_files, **kwargs):
        seen.append(("backfill", set(target_files)))
        return catalog, False

    expand = cli._expand_ddl_impact_targets

    def expand_after_backfill(statements, catalog, target_files, previous):
        seen.append(("expand", set(target_files)))
        return expand(statements, catalog, target_files, previous)

    monkeypatch.setattr(online, "backfill_catalog", backfill)
    monkeypatch.setattr(cli, "_expand_ddl_impact_targets", expand_after_backfill)
    assert cli.main([
        "audit", str(tmp_path), "--changed-files", "./ddl.sql", "--fail-on", "none",
        "--dsn", "mysql://ro@host/db", "--format", "json",
    ]) == 0
    assert seen == [("backfill", {"ddl.sql"}), ("expand", {"ddl.sql"})]
    assert json.loads(capsys.readouterr().out)["summary"]["files_scanned"] == 2

    stmt = parse_sql_text("USE CATALOG external; SELECT id FROM t;")[-1]
    assert cli._scoped_table_name("t", stmt) == "t"
    previous = parse_sql_text("USE db; CREATE TABLE dropped (id BIGINT);")
    current = parse_sql_text(
        "USE db; CREATE VIEW reader AS SELECT id FROM dropped;", file_path="query.sql"
    )
    assert expand(current, build_catalog(current), set(), previous) == {"query.sql"}


def test_online_backfill_selects_target_statements_with_empty_fallback(monkeypatch):
    statements = [
        *parse_sql_text("SELECT id FROM a;", file_path="a.sql"),
        *parse_sql_text("SELECT id FROM b;", file_path="b.sql"),
    ]
    catalog = build_catalog(statements)
    requested = []

    def fake_fetch(dsn, tables):
        requested.append(tables)
        return catalog

    monkeypatch.setattr(online, "fetch_online_catalog", fake_fetch)
    online.backfill_catalog("mysql://ro@host/db", statements, catalog, {"a.sql"})
    online.backfill_catalog("mysql://ro@host/db", statements, catalog, set())
    assert requested == [["a"], ["a", "b"]]
