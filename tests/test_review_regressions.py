"""Regression tests for reviewed SQL, catalog, profile, cache, and MCP behavior."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import random
from collections import OrderedDict
from pathlib import Path

import pytest
from sqlglot import exp

from lakehouse_doctor import cache
from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.cli import main
from lakehouse_doctor.mcp_server import _render_rules_markdown, serve_stdio
from lakehouse_doctor.models import Diagnostic, Severity
from lakehouse_doctor.parser import parse_sql_text
from lakehouse_doctor.profile_analyzer import diff_profiles
from lakehouse_doctor.rules import DDL_RULES, run_audit_with_report

_ORDERS = "CREATE TABLE orders (id BIGINT, dt DATE, note VARCHAR(200));"
_PARTITIONED = "CREATE TABLE part_t (id BIGINT, dt {type}) PARTITION BY RANGE(dt) ();"


def _findings(ddl: str, query: str, rule_id: str) -> list[Diagnostic]:
    statements = parse_sql_text(ddl, file_path="schema.sql") + parse_sql_text(query, file_path="query.sql")
    diagnostics, _ = run_audit_with_report(statements, build_catalog(statements))
    assert not [diag for diag in diagnostics if diag.rule_id == "LH001"]
    return [diag for diag in diagnostics if diag.rule_id == rule_id]


def test_doris_aggregate_types_with_range_partitions() -> None:
    statements = parse_sql_text("""
        CREATE TABLE metrics (
            dt DATE,
            visitors BITMAP BITMAP_UNION,
            slow PERCENTILE,
            latency QUANTILE_STATE QUANTILE_UNION,
            unique_visits HLL HLL_UNION,
            total AGG_STATE<SUM, INT>
        )
        AGGREGATE KEY(dt)
        PARTITION BY RANGE(dt) (PARTITION p1 VALUES LESS THAN ('2026-02-01'))
        DISTRIBUTED BY HASH(dt) BUCKETS 4;
        """, dialect="doris")
    assert statements[0].parse_error is None
    catalog = build_catalog(statements)
    metrics = catalog.tables["metrics"]
    assert metrics.table_model == "AGGREGATE"
    assert metrics.partition_columns == ["dt"]
    assert {name: col.data_type for name, col in metrics.columns.items()} == {
        "dt": "DATE", "visitors": "BITMAP", "slow": "PERCENTILE",
        "latency": "QUANTILE_STATE", "unique_visits": "HLL", "total": "AGG_STATE<SUM, INT>",
    }
    assert run_audit_with_report(statements, catalog)[1].complete


def test_starrocks_primary_key_range_ddl_without_comment() -> None:
    statements = parse_sql_text("""
        CREATE TABLE events (id BIGINT NOT NULL, dt DATE NOT NULL)
        PRIMARY KEY(id, dt)
        PARTITION BY RANGE(dt) (PARTITION p1 VALUES LESS THAN ('2026-02-01'))
        DISTRIBUTED BY HASH(id) BUCKETS 4;
        """, dialect="starrocks")
    assert statements[0].parse_error is None
    catalog = build_catalog(statements)
    events = catalog.tables["events"]
    assert list(events.columns) == ["id", "dt"]
    assert events.table_model == "PRIMARY"
    assert events.key_columns == ["id", "dt"]
    assert events.partition_columns == ["dt"]
    assert events.comment is None
    assert run_audit_with_report(statements, catalog)[1].complete


def test_flink_watermark_is_not_a_catalog_column() -> None:
    statements = parse_sql_text("""
        CREATE TABLE stream_events (
            id BIGINT,
            ts TIMESTAMP(3),
            WATERMARK FOR ts AS ts - INTERVAL '5' SECOND
        ) WITH ('connector' = 'kafka');
        """, dialect="flink")
    assert statements[0].parse_error is None
    catalog = build_catalog(statements)
    assert {name: col.data_type for name, col in catalog.tables["stream_events"].columns.items()} == {
        "id": "BIGINT", "ts": "TIMESTAMP(3)",
    }
    assert run_audit_with_report(statements, catalog)[1].complete


def test_alter_partition_parse_failure_is_reported_but_valid_actions_are_clean() -> None:
    ddl = _PARTITIONED.format(type="DATE")
    valid = parse_sql_text(ddl + "ALTER TABLE part_t DROP PARTITION p1; ALTER TABLE part_t COMPACT;")
    assert all(stmt.parse_error is None for stmt in valid)
    diagnostics, coverage = run_audit_with_report(valid, build_catalog(valid))
    assert not [diag for diag in diagnostics if diag.rule_id == "LH001"]
    assert coverage.parsed_normalized == 0
    assert coverage.complete

    invalid = parse_sql_text(ddl + "ALTER TABLE part_t DROP PARTITION p1, DROP PARTITION IF;")
    assert invalid[-1].parse_error
    diagnostics, coverage = run_audit_with_report(invalid, build_catalog(invalid))
    assert [diag.rule_id for diag in diagnostics if diag.severity == Severity.CRITICAL] == ["LH001"]
    assert coverage.parse_errors == 1
    assert not coverage.complete


def test_view_columns_are_audited_without_table_model_checks() -> None:
    statements = [
        *parse_sql_text(_ORDERS, file_path="table.sql"),
        *parse_sql_text("CREATE VIEW dwd_order_ids AS SELECT id FROM orders;", file_path="view.sql"),
        *parse_sql_text("SELECT bogus_col FROM dwd_order_ids;", file_path="query.sql"),
    ]
    catalog = build_catalog(statements)
    view = catalog.tables["dwd_order_ids"]
    assert view.table_model == "VIEW"
    assert view.columns["id"].data_type == "BIGINT"
    diagnostics, coverage = run_audit_with_report(statements, catalog)
    ddl_ids = {rule.spec.rule_id for rule in DDL_RULES}
    assert not any(diag.rule_id in ddl_ids for diag in diagnostics if diag.file_path == "view.sql")
    assert [(diag.file_path, diag.rule_id) for diag in diagnostics if diag.severity == Severity.CRITICAL] == [
        ("query.sql", "LH210"),
    ]
    assert coverage.complete


def test_create_table_like_reports_unresolved_schema_on_definition_and_use() -> None:
    ddl = parse_sql_text("CREATE TABLE t1 (id INT); CREATE TABLE t2 LIKE t1;", file_path="schema.sql")
    query = parse_sql_text("SELECT bogus_col FROM t2;", file_path="query.sql")
    catalog = build_catalog(ddl + query)
    assert catalog.tables["t2"].columns["id"].data_type == "INT"
    diagnostics, coverage = run_audit_with_report(ddl + query, catalog)
    assert any(diag.rule_id == "LH210" and "bogus_col" in diag.message for diag in diagnostics)
    assert coverage.complete

    unresolved = parse_sql_text("CREATE TABLE t LIKE missing_src;", file_path="schema.sql")
    query = parse_sql_text("SELECT id FROM t;", file_path="query.sql")
    catalog = build_catalog(unresolved + query)
    assert not catalog.tables["t"].columns
    for target in ("schema.sql", "query.sql"):
        _, coverage = run_audit_with_report(unresolved + query, catalog, target_files={target})
        assert not coverage.complete
        assert len(coverage.indeterminate_checks) == 1
        entry = coverage.indeterminate_checks[0]
        assert (entry["rule_id"], entry["file_path"], entry["line"], entry["table"]) == (
            "CATALOG", target, 1, "t",
        )
        assert entry["reason"]


@pytest.mark.parametrize(("sql", "missing"), [
    ("WITH c AS (SELECT id, dt FROM orders) SELECT c.missing_col FROM c;", ("missing_col",)),
    ("WITH c AS (SELECT id, dt FROM orders) SELECT missing_col FROM c;", ("missing_col",)),
    ("SELECT x.missing_col FROM (SELECT id, dt FROM orders) x;", ("missing_col",)),
    ("SELECT missing_col FROM (SELECT id, dt FROM orders) x;", ("missing_col",)),
    (
        "SELECT x.missing_col FROM orders JOIN (SELECT id FROM orders) x ON orders.id = x.id;",
        ("missing_col",),
    ),
    (
        "INSERT INTO tgt (id, dt) WITH c AS (SELECT id, dt FROM orders) SELECT nope1, nope2 FROM c;",
        ("nope1", "nope2"),
    ),
    (
        "WITH a AS (SELECT o.* FROM orders o), b AS (SELECT * FROM a) SELECT b.missing_col FROM b;",
        ("missing_col",),
    ),
    (
        "WITH c(k) AS (SELECT id FROM orders UNION ALL SELECT id AS other FROM orders) "
        "SELECT c.id, c.k FROM c;",
        ("id",),
    ),
])
def test_cte_and_derived_unknown_columns(sql: str, missing: tuple[str, ...]) -> None:
    diagnostics = _findings(_ORDERS + "CREATE TABLE tgt (id BIGINT, dt DATE);", sql, "LH210")
    assert len(diagnostics) == len(missing)
    assert all(any(f"`{col}`" in diag.message for diag in diagnostics) for col in missing)


def test_long_cte_chain_propagates_columns_in_definition_order() -> None:
    definitions = ["c0 AS (SELECT id FROM orders)"]
    definitions.extend(f"c{i} AS (SELECT * FROM c{i-1})" for i in range(1, 350))
    query = f"WITH {', '.join(definitions)} SELECT c349.missing_col FROM c349;"
    diagnostics = _findings(_ORDERS, query, "LH210")
    assert len(diagnostics) == 1
    assert "`missing_col`" in diagnostics[0].message


@pytest.mark.parametrize("query", [
    "WITH c AS (SELECT * FROM unknown_table), d AS (SELECT c.* FROM c) SELECT d.valid_col FROM d;",
    "SELECT valid_col FROM (SELECT u.* FROM unknown_table u) x;",
    "SELECT x.valid_col FROM (SELECT * FROM orders JOIN unknown_table u ON orders.id = u.id) x;",
])
def test_unknown_star_keeps_virtual_schema_indeterminate(query: str) -> None:
    assert not _findings(_ORDERS, query, "LH210")


def test_lh202_audits_the_physical_scan_under_virtual_sources() -> None:
    ddl = _PARTITIONED.format(type="DATE")
    for query in (
        "WITH c AS (SELECT * FROM part_t WHERE dt = '2026-01-01') SELECT id FROM c;",
        "SELECT id FROM (SELECT * FROM part_t WHERE dt = '2026-01-01') x;",
    ):
        assert not _findings(ddl, query, "LH202")
    diagnostics = _findings(ddl, "WITH c AS (SELECT id FROM part_t) SELECT id FROM c;", "LH202")
    assert len(diagnostics) == 1
    assert "`part_t`" in diagnostics[0].message


@pytest.mark.parametrize("sql", [
    "DELETE FROM t;",
    "DELETE FROM t WHERE TRUE;",
    "DELETE FROM t WHERE (1 = 1);",
    "UPDATE t SET a = 1;",
    "UPDATE t SET a = 1 WHERE TRUE;",
    "UPDATE t SET a = 1 WHERE 1 = 1;",
    "TRUNCATE TABLE t;",
    "DROP TABLE t;",
    "DROP DATABASE IF EXISTS db;",
    "DROP SCHEMA db;",
])
def test_lh213_flags_destructive_writes(sql: str) -> None:
    diagnostics = _findings("CREATE TABLE t (a INT);", sql, "LH213")
    assert [diag.severity for diag in diagnostics] == [Severity.CRITICAL]


@pytest.mark.parametrize("sql", [
    "DELETE FROM t WHERE FALSE;",
    "UPDATE t SET a = 1 WHERE a = 2;",
    "DROP TEMPORARY TABLE t;",
    "DROP VIEW v;",
])
def test_lh213_allows_filtered_writes_and_temporary_drops(sql: str) -> None:
    assert not _findings("CREATE TABLE t (a INT);", sql, "LH213")


def test_lh213_command_fallback_and_mcp_catalog() -> None:
    for sql in ("TRUNCATE TABLE t", "DROP TABLE t", "DROP DATABASE db", "DROP SCHEMA db"):
        statement = parse_sql_text(sql)[0]
        keyword, rest = sql.split(" ", maxsplit=1)
        statement.expression = exp.Command(this=keyword, expression=rest)
        diagnostics, _ = run_audit_with_report([statement], build_catalog([statement]))
        assert [diag.severity for diag in diagnostics if diag.rule_id == "LH213"] == [Severity.CRITICAL]
    markdown = _render_rules_markdown()
    assert "| `LH213` | `CRITICAL` | Destructive or unfiltered write statement |" in markdown
    assert "CASE WHEN" in markdown
    assert "CHAR/VARCHAR narrowing" in markdown


@pytest.mark.parametrize("write", ["DELETE FROM part_t", "UPDATE part_t SET id = 2"])
def test_lh202_requires_partition_predicate_on_filtered_writes(write: str) -> None:
    ddl = _PARTITIONED.format(type="DATE")
    assert not _findings(ddl, f"{write};", "LH202")
    assert _findings(ddl, f"{write} WHERE id = 1;", "LH202")
    assert not _findings(ddl, f"{write} WHERE id = 1;", "LH213")
    assert not _findings(ddl, f"{write} WHERE dt = '2026-01-01';", "LH202")


def test_lh203_checks_case_and_boolean_projections() -> None:
    sql = "SELECT CASE WHEN user_id = 'abc' THEN 1 END, order_id = 'xyz' FROM events;"
    diagnostics = _findings("CREATE TABLE events (user_id BIGINT, order_id BIGINT);", sql, "LH203")
    assert len(diagnostics) == 2
    assert any("user_id = 'abc'" in diag.message for diag in diagnostics)
    assert any("order_id = 'xyz'" in diag.message for diag in diagnostics)


def test_lh203_resolves_projection_types_through_cte_and_derived_table() -> None:
    sql = (
        "WITH c AS (SELECT COUNT(*) AS qty, CAST(1 AS VARCHAR(20)) AS label FROM orders) "
        "SELECT x.qty = 'abc', x.label BETWEEN 1 AND 3 FROM (SELECT c.* FROM c) x;"
    )
    diagnostics = _findings(_ORDERS, sql, "LH203")
    assert len(diagnostics) == 2
    assert any("x.qty = 'abc'" in diag.message for diag in diagnostics)
    assert any("x.label BETWEEN 1 AND 3" in diag.message for diag in diagnostics)


@pytest.mark.parametrize(("source", "target", "query"), [
    ("VARCHAR(200)", "VARCHAR(10)", "SELECT y FROM v200"),
    ("VARCHAR(200)", "VARCHAR(10)", "WITH c AS (SELECT y FROM v200) SELECT * FROM c"),
    ("CHAR(200)", "NCHAR(10)", "SELECT * FROM (SELECT y FROM v200) x"),
    ("NVARCHAR(200)", "VARCHAR(10)", "SELECT y FROM v200"),
])
def test_lh211_flags_declared_string_length_narrowing(source: str, target: str, query: str) -> None:
    ddl = f"CREATE TABLE v10 (x {target}); CREATE TABLE v200 (y {source});"
    diagnostics = _findings(ddl, f"INSERT INTO v10 (x) {query};", "LH211")
    assert [diag.severity for diag in diagnostics] == [Severity.WARNING]
    assert "String truncation risk" in diagnostics[0].message


@pytest.mark.parametrize("source", ["VARCHAR(10)", "VARCHAR(2)", "STRING"])
def test_lh211_allows_equal_wider_or_unspecified_source_lengths(source: str) -> None:
    ddl = f"CREATE TABLE v10 (x VARCHAR(10)); CREATE TABLE source_table (y {source});"
    assert not _findings(ddl, "INSERT INTO v10 (x) SELECT y FROM source_table;", "LH211")


@pytest.mark.parametrize(("type_decl", "pattern", "bound"), [
    ("DATE", "2026-01%", False),
    ("TIMESTAMP", "2026-01%", False),
    ("INT", "2026%", False),
    ("VARCHAR(10)", "2026-01%", True),
    ("VARCHAR(10)", "%2026-01", False),
    ("VARCHAR(10)", "_026-01%", False),
    ("VARCHAR(10)", "%%", False),
])
def test_lh202_like_requires_a_string_partition_and_literal_prefix(
    type_decl: str, pattern: str, bound: bool,
) -> None:
    ddl = _PARTITIONED.format(type=type_decl)
    found = _findings(ddl, f"SELECT id FROM part_t WHERE dt LIKE '{pattern}';", "LH202")
    assert bool(found) is not bound


def test_changed_files_counts_failed_ddl_outside_targets(tmp_path: Path, capsys) -> None:
    (tmp_path / "broken.sql").write_text("CREATE TABLE broken (id BOGUS_TYPE);", encoding="utf-8")
    (tmp_path / "query.sql").write_text("SELECT 1;", encoding="utf-8")
    assert main([
        "audit", str(tmp_path), "--changed-files", "query.sql", "--format", "json",
        "--fail-on", "none",
    ]) == 0
    report = json.loads(capsys.readouterr().out)
    coverage = report["coverage"]
    assert coverage["files_scanned"] == 1
    assert coverage["parse_errors"] == 0
    assert coverage["complete"] is False
    assert len(coverage["indeterminate_checks"]) == 1
    entry = coverage["indeterminate_checks"][0]
    assert (entry["rule_id"], entry["file_path"], entry["line"]) == ("CATALOG", "broken.sql", 1)
    assert entry["reason"]


def _profile(sql: str, total: str) -> str:
    return f"""Query:
  Query ID: 01-02
  SQL Statement: {sql}
  Total: {total}
  Execution Time: {total}
Fragment 0:
  Pipeline 0:
    OLAP_SCAN_OPERATOR (plan_node_id=1):
      - TableName: orders
      - RowsRead: 100
      - OperatorTotalTime: 100ms
"""


def test_profile_diff_checks_sql_when_operators_match() -> None:
    original = _profile("SELECT id FROM orders WHERE id > 3", "1000ms")
    unrelated = _profile("SELECT id FROM refunds WHERE id > 3", "500ms")
    different = diff_profiles(original, unrelated)
    assert different.comparable is False
    assert different.speedup_ratio is None
    assert any("reference different tables" in warning for warning in different.comparability_warnings)

    tuned = _profile("SELECT o.id FROM orders AS o WHERE o.id > 3", "500ms")
    comparable = diff_profiles(original, tuned)
    assert comparable.comparable is True
    assert comparable.speedup_ratio == 2.0


@pytest.mark.parametrize("sharded", [False, True])
def test_large_parse_bundle_reloads_from_disk(tmp_path: Path, monkeypatch, sharded: bool) -> None:
    cache_path = tmp_path / "cache"
    monkeypatch.setenv("LH_DOCTOR_CACHE_DIR", str(cache_path))
    monkeypatch.delenv("LH_DOCTOR_NO_CACHE", raising=False)
    monkeypatch.setattr(cache, "_PARSE_CACHE", OrderedDict())
    monkeypatch.setattr(cache, "_loaded_bundle", None)
    source = tmp_path / "query.sql"
    size = 17 * 1024 * 1024
    # Seeded noise still exceeds the shard limit after compression.
    payload = (
        base64.b64encode(random.Random(213).randbytes(size)).decode("ascii") if sharded else "a" * size
    )
    sql = f"SELECT 1 /* {payload} */"
    source.write_text(sql, encoding="utf-8")
    statements = parse_sql_text("SELECT 1;", file_path=source.name)
    statements[0].sql = sql
    cache.save_parse_cache_bundle(tmp_path, "auto", [(source, source.name, None, statements)])
    assert len(list(cache_path.glob("*.pkl"))) == (3 if sharded else 1)
    assert cache.get_cached_file_statements(source, source.name, "auto", persist_disk=False) is None

    cache.load_parse_cache_bundle(tmp_path, "auto")
    restored = cache.get_cached_file_statements(source, source.name, "auto", persist_disk=False)
    assert restored is not None and len(restored) == 1
    assert restored[0].expression.sql() == "SELECT 1"
    assert hashlib.sha256(restored[0].sql.encode()).digest() == hashlib.sha256(sql.encode()).digest()


def test_mcp_bad_content_length_yields_one_framed_parse_error() -> None:
    stream = io.BytesIO(
        b"Content-Length: abc\r\n\r\n"
        b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
        b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
    )
    output = io.BytesIO()
    serve_stdio(stream, output)
    header, body = output.getvalue().split(b"\r\n\r\n", maxsplit=1)
    assert header == f"Content-Length: {len(body)}".encode("ascii")
    error = json.loads(body)
    assert error["jsonrpc"] == "2.0"
    assert error["id"] is None
    assert error["error"]["code"] == -32700
    assert "Invalid Content-Length" in error["error"]["message"]
