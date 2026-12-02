"""Regression tests for v0.8.0 review fixes: Catalog namespaces, lineage guards, LH202, coverage, and Profile budgets."""

from __future__ import annotations

import json
from pathlib import Path

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.cli import main
from lakehouse_doctor.lineage import analyze_impact, build_lineage
from lakehouse_doctor.mcp_server import LakehouseMcpServer
from lakehouse_doctor.parser import parse_sql_text
from lakehouse_doctor.profile_analyzer import analyze_profile, diff_profiles
from lakehouse_doctor.rules import run_audit, run_audit_with_report


def test_broken_ddl_triggers_lh001_and_does_not_enter_catalog() -> None:
    sql = """
    CREATE TABLE orders (;
    CREATE TABLE half_open (id INT, name VARCHAR(32);
    CREATE TABLE valid_orders (id BIGINT COMMENT 'id')
    DUPLICATE KEY(id) COMMENT 'ok' DISTRIBUTED BY HASH(id) BUCKETS 4;
    """
    stmts = parse_sql_text(sql)
    catalog = build_catalog(stmts)
    assert list(catalog.tables.keys()) == ["valid_orders"]
    assert catalog.get("orders") is None
    assert catalog.get("half_open") is None

    diags = run_audit(stmts, catalog)
    lh001_lines = [d.line for d in diags if d.rule_id == "LH001"]
    assert len(lh001_lines) == 2


def test_three_part_catalog_strict_namespace_layer_and_alter_sync() -> None:
    ddl = """
    CREATE TABLE cat_a.sales.orders (
        order_id BIGINT COMMENT 'id',
        dt DATE COMMENT 'dt'
    )
    DUPLICATE KEY(order_id)
    COMMENT 'a'
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(order_id) BUCKETS 4;

    CREATE TABLE cat_b.sales.orders (
        order_id VARCHAR(64) COMMENT 'id',
        dt DATE COMMENT 'dt'
    )
    DUPLICATE KEY(order_id)
    COMMENT 'b'
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(order_id) BUCKETS 4;

    CREATE TABLE ods.events (
        event_id BIGINT COMMENT 'id',
        user_id BIGINT COMMENT 'uid',
        dt DATE COMMENT 'dt'
    )
    PRIMARY KEY(event_id, dt)
    COMMENT 'events'
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(user_id) BUCKETS 4;

    ALTER TABLE ods.events RENAME COLUMN user_id TO account_id;
    ALTER TABLE ods.events RENAME COLUMN dt TO biz_dt;
    ALTER TABLE ods.events DROP COLUMN event_id;
    """
    stmts = parse_sql_text(ddl)
    catalog = build_catalog(stmts)

    # Multi-catalog tables with identical db.table must both coexist
    assert "cat_a.sales.orders" in catalog.tables
    assert "cat_b.sales.orders" in catalog.tables
    assert catalog.resolve("cat_a.sales.orders")[0].get_column("order_id").normalized_type == "INT"
    assert catalog.resolve("cat_b.sales.orders")[0].get_column("order_id").normalized_type == "STRING"

    # Unqualified or partially qualified ambiguous names must report 'ambiguous'
    schema_ambig, status_ambig, candidates = catalog.resolve("sales.orders")
    assert schema_ambig is None
    assert status_ambig == "ambiguous"
    assert candidates == ["cat_a.sales.orders", "cat_b.sales.orders"]

    assert catalog.resolve("orders")[1] == "ambiguous"

    # Wrong database name must NEVER silently resolve to another scoped table
    assert catalog.resolve("nonexistent.events") == (None, "missing", [])
    assert catalog.resolve("nonexistent.orders") == (None, "missing", [])

    # Layer inferred from schema/database prefix, not bare name alone
    events = catalog.get("ods.events")
    assert events is not None
    assert events.layer == "ODS"

    # ALTER RENAME / DROP synced into key/partition/bucket metadata
    assert events.key_columns == ["biz_dt"]
    assert events.partition_columns == ["biz_dt"]
    assert events.bucket_columns == ["account_id"]


def test_lh202_rejects_or_tautology_and_bare_column_join_allows_equivalence() -> None:
    ddl = """
    CREATE TABLE ods_a (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 'a' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    CREATE TABLE ods_b (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 'b' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;
    """
    cat = build_catalog(parse_sql_text(ddl))

    # 1. OR 1=1 defeats partition pruning -> must fire LH202
    or_tautology = "SELECT id FROM ods_a WHERE dt = '2026-12-01' OR 1=1;"
    assert "LH202" in {d.rule_id for d in run_audit(parse_sql_text(or_tautology), cat)}

    # 2. Disjunction where EVERY branch constrains partition column -> clean
    or_valid = "SELECT id FROM ods_a WHERE dt = '2026-12-01' OR dt = '2026-12-02';"
    assert "LH202" not in {d.rule_id for d in run_audit(parse_sql_text(or_valid), cat)}

    # 3. Bare join equality a.dt = b.dt without any constant filter -> must fire LH202 on both tables
    bare_join = "SELECT a.id FROM ods_a a JOIN ods_b b ON a.id = b.id AND a.dt = b.dt;"
    lh202_msgs = [d.message for d in run_audit(parse_sql_text(bare_join), cat) if d.rule_id == "LH202"]
    assert len(lh202_msgs) == 2

    # 4. Equijoin + constant filter on one side transitively constrains partner partition
    eq_with_filter = (
        "SELECT a.id FROM ods_a a JOIN ods_b b ON a.id = b.id AND a.dt = b.dt "
        "WHERE a.dt = '2026-12-01';"
    )
    assert "LH202" not in {d.rule_id for d in run_audit(parse_sql_text(eq_with_filter), cat)}

    # 5. CTE outer OR 1=1 cannot satisfy inner scan
    cte_or = "WITH c AS (SELECT id, dt FROM ods_a) SELECT id FROM c WHERE c.dt = '2026-12-01' OR 1=1;"
    assert "LH202" in {d.rule_id for d in run_audit(parse_sql_text(cte_or), cat)}


def test_lineage_unknown_star_stops_positional_shift_and_deep_reverse_views() -> None:
    sql_star = """
    CREATE TABLE known_s (id BIGINT COMMENT 'id', amount DECIMAL(10, 2) COMMENT 'amt')
    DUPLICATE KEY(id) COMMENT 's' DISTRIBUTED BY HASH(id) BUCKETS 4;

    CREATE TABLE dst (id BIGINT COMMENT 'id', amount DECIMAL(10, 2) COMMENT 'amt')
    DUPLICATE KEY(id) COMMENT 'd' DISTRIBUTED BY HASH(id) BUCKETS 4;

    INSERT INTO dst (id, amount)
    SELECT u.*, s.amount
    FROM unknown_u u
    JOIN known_s s ON u.id = s.id;
    """
    stmts = parse_sql_text(sql_star)
    graph = build_lineage(stmts, build_catalog(stmts))
    # Must NEVER wrongly shift s.amount into dst.id
    assert not any(
        e.source_table == "known_s" and e.source_column == "amount" and e.target_column == "id"
        for e in graph.column_edges
    )

    # Reverse-ordered 6-layer SELECT * view chain must resolve end-to-end
    reverse_views = """
    CREATE VIEW v6 AS SELECT * FROM v5;
    CREATE VIEW v5 AS SELECT * FROM v4;
    CREATE VIEW v4 AS SELECT * FROM v3;
    CREATE VIEW v3 AS SELECT * FROM v2;
    CREATE VIEW v2 AS SELECT * FROM v1;
    CREATE VIEW v1 AS SELECT * FROM base_t;
    CREATE TABLE base_t (id BIGINT COMMENT 'id', val STRING COMMENT 'val')
    DUPLICATE KEY(id) COMMENT 'b' DISTRIBUTED BY HASH(id) BUCKETS 4;
    """
    v_stmts = parse_sql_text(reverse_views)
    v_graph = build_lineage(v_stmts, build_catalog(v_stmts))
    imp = analyze_impact(v_graph, "base_t", target_column="val", direction="downstream")
    assert {n.table for n in imp.affected} == {"v1", "v2", "v3", "v4", "v5", "v6"}


def test_audit_coverage_contract_across_cli_sarif_and_mcp(tmp_path: Path, capsys) -> None:
    sql_file = tmp_path / "audit_case.sql"
    sql_file.write_text(
        """
        CREATE TABLE t_ok (id BIGINT COMMENT 'id')
        DUPLICATE KEY(id) COMMENT 't' DISTRIBUTED BY HASH(id) BUCKETS 4;

        SELECT * FROM t_ok; -- noqa: LH204
        SELECT x FROM ghost_missing;
        CREATE TABLE bad_ddl (;
        """,
        encoding="utf-8",
    )
    stmts = parse_sql_text(sql_file.read_text(encoding="utf-8"), file_path="audit_case.sql")
    diags, cov = run_audit_with_report(stmts, build_catalog(stmts), file_count=1)
    assert not cov.complete
    assert cov.parse_errors == 1
    assert cov.missing_tables == ["ghost_missing"]
    assert cov.suppressed_count == 1
    assert cov.suppressed_by_rule == {"LH204": 1}
    assert any(d.rule_id == "LH001" for d in diags)

    assert main(["audit", str(sql_file), "--format", "json", "--fail-on", "none"]) == 0
    json_payload = json.loads(capsys.readouterr().out)
    assert json_payload["coverage"]["complete"] is False
    assert json_payload["coverage"]["missing_tables"] == ["ghost_missing"]
    assert json_payload["coverage"]["suppressed_count"] == 1

    assert main(["audit", str(sql_file), "--format", "sarif", "--fail-on", "none"]) == 0
    sarif_payload = json.loads(capsys.readouterr().out)
    assert sarif_payload["runs"][0]["properties"]["auditCoverage"]["suppressed_by_rule"] == {"LH204": 1}

    # Text output when only suppressed/missing items exist must NOT claim clean pass blindly
    suppressed_only = tmp_path / "suppressed_only.sql"
    suppressed_only.write_text(
        """
        CREATE TABLE t_ok (id BIGINT COMMENT 'id')
        DUPLICATE KEY(id) COMMENT 't' DISTRIBUTED BY HASH(id) BUCKETS 4;
        SELECT * FROM t_ok; -- noqa: LH204
        """,
        encoding="utf-8",
    )
    assert main(["audit", str(suppressed_only), "--fail-on", "none"]) == 0
    txt_out = capsys.readouterr().out
    assert "suppressed=1" in txt_out
    assert "coverage is incomplete" in txt_out.lower()

    server = LakehouseMcpServer()
    mcp_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 101,
            "method": "tools/call",
            "params": {"name": "audit_sql", "arguments": {"path": str(sql_file)}},
        }
    )
    mcp_data = json.loads(mcp_resp["result"]["content"][0]["text"])
    assert mcp_data["coverage"]["missing_tables"] == ["ghost_missing"]
    assert mcp_data["coverage"]["parse_errors"] == 1


def test_profile_coverage_diff_comparability_and_ai_json_budget(tmp_path: Path, capsys) -> None:
    # 1. Same operator ID across two DIFFERENT tables must NOT be paired as identical operator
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
    assert any("No overlapping operators" in w for w in diff_tables.comparability_warnings)
    assert all(d.status in {"removed", "added"} for d in diff_tables.operator_diffs)

    # 2. Unparseable garbage 'after' text must NOT mark findings as resolved
    diff_garbage = diff_profiles(p_orders, "not a query profile at all\njust noise")
    assert diff_garbage.comparable is False
    assert diff_garbage.resolved_findings == []
    assert diff_garbage.after_coverage["recognized_format"] is False

    # 3. Single profile ai-json shrinks README profile below raw input AND obeys tight max_chars
    repo_root = Path(__file__).resolve().parents[1]
    raw_doris = (repo_root / "examples" / "profiles" / "doris_skewed_broadcast_join.txt").read_text(
        encoding="utf-8"
    )
    report = analyze_profile(raw_doris)
    assert report.coverage_dict()["recognized_format"] is True
    assert report.coverage_dict()["metric_coverage_ratio"] > 0.5

    ai_default = report.to_ai_summary_dict()
    assert ai_default["compression_stats"]["summary_chars"] < report.raw_char_count
    assert ai_default["compression_stats"]["compression_ratio"] > 0

    ai_tight = report.to_ai_summary_dict(max_chars=900)
    assert len(json.dumps(ai_tight, ensure_ascii=False, separators=(",", ":"))) <= 900
    assert ai_tight["compression_stats"]["truncated"] is True
    assert ai_tight["compression_stats"]["output_budget_chars"] == 900

    # 4. --diff --format ai-json produces compact budgeted summary different from full JSON
    f1 = tmp_path / "b.txt"
    f2 = tmp_path / "a.txt"
    tuned = (repo_root / "examples" / "profiles" / "doris_skewed_broadcast_join_tuned.txt").read_text(
        encoding="utf-8"
    )
    f1.write_text(raw_doris, encoding="utf-8")
    f2.write_text(tuned, encoding="utf-8")

    assert main(["profile", str(f1), "--diff", str(f2), "--format", "json"]) == 0
    full_diff_out = capsys.readouterr().out
    assert main(["profile", str(f1), "--diff", str(f2), "--format", "ai-json"]) == 0
    ai_diff_out = capsys.readouterr().out

    assert ai_diff_out != full_diff_out
    assert len(ai_diff_out) < len(full_diff_out)
    ai_diff_obj = json.loads(ai_diff_out)
    assert "findings_summary" in ai_diff_obj
    assert ai_diff_obj["comparable"] is True

    diff_tight = diff_profiles(raw_doris, tuned).to_ai_summary_dict(max_chars=650)
    assert len(json.dumps(diff_tight, ensure_ascii=False, separators=(",", ":"))) <= 650
