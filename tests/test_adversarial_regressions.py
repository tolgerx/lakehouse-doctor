"""Adversarial and negative-corpus regression tests from independent code audit."""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import sqlglot
from sqlglot import exp

from lakehouse_doctor.catalog import build_catalog, parse_table_ddl
from lakehouse_doctor.cli import _write_output
from lakehouse_doctor.formatters import compute_audit_scorecard
from lakehouse_doctor.mcp_server import LakehouseMcpServer
from lakehouse_doctor.models import Diagnostic, Severity, infer_layer
from lakehouse_doctor.parser import parse_sql_text
from lakehouse_doctor.profile_analyzer import diff_profiles, parse_duration_ms, parse_profile
from lakehouse_doctor.rules import run_audit
from lakehouse_doctor.rules.dml_rules import _get_from_clause
from lakehouse_doctor.template_preprocessor import preprocess_sql_templates


def _audit(sql: str, dialect: str = "auto") -> list[Diagnostic]:
    stmts = parse_sql_text(sql, dialect=dialect)
    catalog = build_catalog(stmts)
    return run_audit(stmts, catalog)


def test_sqlglot_from_clause_compat() -> None:
    sel = sqlglot.parse_one("SELECT id FROM ods_orders")
    assert isinstance(sel, exp.Select)
    # Simulate sqlglot 25.x where key was `from` instead of `from_`
    if "from_" in sel.args:
        from_node = sel.args.pop("from_")
        sel.args["from"] = from_node
    assert _get_from_clause(sel) is not None


def test_profile_doris_sec_min_hr_and_legacy_nodes() -> None:
    assert parse_duration_ms("4sec339ms") == 4339.0
    assert parse_duration_ms("1min2sec") == 62_000.0
    assert parse_duration_ms("5sec") == 5000.0
    assert parse_duration_ms("2hr1min3sec") == 7_263_000.0

    before = """
    Query Profile:
      Summary:
        - Total: 14sec820ms
      Execution Profile:
        Fragment 0:
          Pipeline 0 (instance_num=16):
            HASH_JOIN_OPERATOR (id=4) (BROADCAST):
              - ExecTime: avg 1sec240ms, max 9sec820ms, min 180.500ms
              - PeakMemoryUsage: sum 6.40 GB, avg 409.60 MB, max 2.85 GB
    """
    after = """
    Query Profile:
      Summary:
        - Total: 2sec140ms
      Execution Profile:
        Fragment 0:
          Pipeline 0 (instance_num=16):
            HASH_JOIN_OPERATOR (id=4) (SHUFFLE):
              - ExecTime: avg 650.000ms, max 720.000ms, min 590.000ms
              - PeakMemoryUsage: sum 320.00 MB, avg 20.00 MB, max 32.00 MB
    """
    diff = diff_profiles(before, after)
    assert diff.before_total_ms == 14820.0
    assert diff.after_total_ms == 2140.0
    assert diff.speedup_ratio == 6.93
    assert diff.operator_diffs[0].status == "improved"

    legacy = """
    Query Profile:
      Summary:
        - Total Time: 4sec500ms
      Execution Profile:
        Fragment 0:
          OLAP_SCAN_NODE (id=0):(Active: 1sec234ms, % non-child: 65.20%)
            - RowsRead: 10.00M (10000000)
            - RowsReturned: 1.00M (1000000)
    """
    rep = parse_profile(legacy)
    assert rep.total_time_ms == 4500.0
    assert len(rep.operators) == 1
    assert rep.operators[0].name == "OLAP_SCAN_NODE"
    assert rep.operators[0].exec_time_ms.max_val == 1234.0


def test_flink_angle_brackets_computed_cols_and_temporal_join() -> None:
    sql = """
    CREATE TABLE k_events (
        id BIGINT,
        amt DECIMAL(18, 2),
        tier AS CASE WHEN amt < 100 THEN 'S' ELSE 'L' END,
        region STRING,
        ts TIMESTAMP(3),
        proc AS PROCTIME(),
        tags ARRAY<STRING>,
        PRIMARY KEY (id) NOT ENFORCED
    ) WITH ('connector' = 'kafka');

    CREATE TABLE dim_u (
        id BIGINT,
        level STRING,
        PRIMARY KEY (id) NOT ENFORCED
    ) WITH ('connector' = 'paimon', 'changelog-producer' = 'lookup', 'snapshot.time-retained' = '24 h');

    SELECT k.id, k.region, k.tier, u.level
    FROM k_events k
    JOIN dim_u FOR SYSTEM_TIME AS OF k.proc AS u
      ON k.id = u.id;
    """
    stmts = parse_sql_text(sql)
    cat = build_catalog(stmts)
    tbl = cat.get("k_events")
    assert tbl is not None
    assert {"id", "amt", "tier", "region", "ts", "proc", "tags"} <= set(tbl.columns)
    assert tbl.get_column("proc").data_type == "COMPUTED"

    diags = run_audit(stmts, cat)
    assert not [d for d in diags if d.severity == Severity.CRITICAL]


def test_alter_table_doris_optional_buckets_layer_inference_and_ddl_cache() -> None:
    sql = """
    CREATE TABLE ods.orders (
        order_id BIGINT COMMENT 'id',
        dt DATE COMMENT 'dt'
    )
    DUPLICATE KEY(order_id)
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(order_id);

    ALTER TABLE ods.orders ADD COLUMN channel VARCHAR(32) COMMENT 'ch';
    ALTER TABLE ods.orders ADD COLUMNS (shop_id BIGINT, coupon_id BIGINT);
    ALTER TABLE ods.orders MODIFY COLUMN channel STRING;
    ALTER TABLE ods.orders RENAME COLUMN coupon_id TO promo_id;
    ALTER TABLE ods.orders DROP COLUMN shop_id;

    SELECT order_id, channel, promo_id
    FROM ods.orders
    WHERE dt = '2026-12-01';
    """
    stmts = parse_sql_text(sql)
    cat = build_catalog(stmts)
    orders = cat.get("ods.orders")
    assert orders is not None
    assert orders.bucket_columns == ["order_id"]
    assert orders.bucket_count == "AUTO"
    assert infer_layer("ods.orders") == "ODS"
    assert infer_layer("dwd_trade.fact_orders") == "DWD"
    assert orders.get_column("channel") is not None
    assert orders.get_column("channel").normalized_type == "STRING"
    assert orders.get_column("promo_id") is not None
    assert orders.get_column("shop_id") is None

    # Cache hit on repeated parse_table_ddl
    first = parse_table_ddl(stmts[0])
    second = parse_table_ddl(stmts[0])
    assert first is second

    diags = run_audit(stmts, cat)
    assert not any(d.rule_id == "LH210" for d in diags)


def test_negative_corpus_eliminates_high_frequency_false_positives() -> None:
    base_ddl = """
    CREATE TABLE ods_orders (
        order_id BIGINT COMMENT 'id',
        user_id BIGINT COMMENT 'uid',
        tags STRING COMMENT 'tags',
        ts TIMESTAMP COMMENT 'ts',
        dt DATE COMMENT 'dt'
    )
    DUPLICATE KEY(order_id)
    COMMENT 'orders'
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(order_id) BUCKETS 4;
    """

    # 1. LH201: scalar subquery inside WHERE must NOT trigger pruning disabled
    d1 = _audit(
        base_ddl + "\nSELECT order_id FROM ods_orders WHERE dt = (SELECT MAX(dt) FROM ods_orders);"
    )
    assert not [d for d in d1 if d.rule_id == "LH201"]

    # 2. LH202: outer WHERE partition filter on CTE must satisfy CTE inner scan
    d2 = _audit(
        base_ddl
        + "\nWITH x AS (SELECT order_id, dt FROM ods_orders) SELECT order_id FROM x WHERE dt = '2026-12-01';"
    )
    assert not [d for d in d2 if d.rule_id == "LH202"]

    # 3. LH210: Doris LATERAL VIEW alias columns must not trigger unknown column
    d3 = _audit(
        base_ddl
        + """
        SELECT o.order_id, tag, tmp.tag
        FROM ods_orders o
        LATERAL VIEW explode_split(o.tags, ',') tmp AS tag
        WHERE o.dt = '2026-12-01';
        """
    )
    assert not [d for d in d3 if d.rule_id == "LH210"]

    # 4. LH001 + LH210: Flink Window TVF TABLE(TUMBLE(...)) parses cleanly
    d4 = _audit(
        base_ddl
        + """
        SELECT window_start, window_end, COUNT(*) AS cnt
        FROM TABLE(TUMBLE(TABLE ods_orders, DESCRIPTOR(ts), INTERVAL '1' MINUTES))
        WHERE dt = '2026-12-01'
        GROUP BY window_start, window_end;
        """,
        dialect="flink",
    )
    assert not [d for d in d4 if d.severity == Severity.CRITICAL]

    # 5. Jinja {% if %}...{% else %}...{% endif %} keeps only one active branch
    jinja_sql = """
    SELECT order_id
    FROM ods_orders
    {% if only_today %}
    WHERE dt = '2026-12-01'
    {% else %}
    WHERE dt >= '2026-11-01'
    {% endif %};
    """
    sanitized, _ = preprocess_sql_templates(jinja_sql)
    assert "WHERE dt = '2026-12-01'" in sanitized
    assert "WHERE dt >= '2026-11-01'" not in sanitized
    stmts_j = parse_sql_text(base_ddl + jinja_sql)
    assert not [d for d in run_audit(stmts_j, build_catalog(stmts_j)) if d.severity == Severity.CRITICAL]


def test_lh202_rejects_is_not_null_and_multi_table_unqualified_leak() -> None:
    ddl = """
    CREATE TABLE ods_a (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 'a' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 2;
    CREATE TABLE ods_b (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt')
    DUPLICATE KEY(id) COMMENT 'b' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 2;
    """
    # `dt IS NOT NULL` does NOT prune partitions
    d_null = _audit(ddl + "\nSELECT id FROM ods_a WHERE dt IS NOT NULL;")
    assert any(d.rule_id == "LH202" for d in d_null)

    # Single unqualified `dt = ...` in two partitioned tables cannot silently satisfy both
    d_multi = _audit(ddl + "\nSELECT a.id FROM ods_a a JOIN ods_b b ON a.id = b.id WHERE dt = '2026-12-01';")
    assert any(d.rule_id == "LH202" for d in d_multi)


def test_normalized_scorecard_mcp_safeguards_and_broken_pipe() -> None:
    # 800 tables with 800 INFO (missing comments) should not collapse to 0/100 F
    info_diags = [
        Diagnostic("LH105", Severity.INFO, "t", "m", "s", f"t{i}.sql", 1) for i in range(800)
    ]
    sc = compute_audit_scorecard(info_diags, statement_count=800)
    assert sc["score"] >= 90
    assert sc["grade"] == "A"

    # MCP initialize negotiates protocolVersion safely
    server = LakehouseMcpServer()
    init_resp = server.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2099-01-01"}}
    )
    assert init_resp["result"]["protocolVersion"] == "2025-03-26"

    # MCP audit_sql max_findings + min_severity + compact JSON
    sql = "\n".join(
        [
            "CREATE TABLE t (id BIGINT, dt DATE) DUPLICATE KEY(id) PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 2;",
            "SELECT * FROM t;",
            "SELECT * FROM t WHERE COALESCE(id, 0) = 1;",
        ]
    )
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "audit_sql",
                "arguments": {
                    "sql": sql,
                    "min_severity": "CRITICAL",
                    "max_findings": 1,
                    "compact": True,
                },
            },
        }
    )
    raw_text = resp["result"]["content"][0]["text"]
    assert "\n" not in raw_text  # compact=True
    payload = json.loads(raw_text)
    assert payload["summary"]["returned_count"] == 1
    assert payload["summary"]["truncated"] is True
    assert all(d["severity"] == "CRITICAL" for d in payload["diagnostics"])

    # MCP explain uses LH_DOCTOR_DSN fallback from environment without needing plaintext in tool args
    with patch.dict(os.environ, {"LH_DOCTOR_DSN": "postgres://bad:secret@127.0.0.1/db"}):
        err_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "audit_sql", "arguments": {"sql": "SELECT 1;", "explain": True}},
            }
        )
        assert err_resp["result"]["isError"] is True
        assert "Unsupported DSN scheme" in err_resp["result"]["content"][0]["text"]

    # BrokenPipeError on stdout is handled gracefully
    with patch("builtins.print", side_effect=BrokenPipeError), patch("sys.stdout.close"):
        _write_output("hello", None)
