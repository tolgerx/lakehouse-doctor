"""Tests for lineage star-guards, deep views, LATERAL VIEW columns, and ambiguous impact failures."""

from __future__ import annotations

from pathlib import Path

import pytest

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.cli import main
from lakehouse_doctor.lineage import AmbiguousTableError, analyze_impact, build_lineage
from lakehouse_doctor.parser import parse_sql_text


def test_unknown_star_halts_positional_shift_and_deep_reverse_views() -> None:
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
    assert not any(
        e.source_table == "known_s" and e.source_column == "amount" and e.target_column == "id"
        for e in graph.column_edges
    )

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


def test_lateral_view_column_lineage_and_ambiguous_impact_error(tmp_path: Path, capsys) -> None:
    sql = """
    CREATE TABLE ods_events (
        event_id BIGINT COMMENT 'id',
        tags ARRAY<STRING> COMMENT 'tags'
    ) DUPLICATE KEY(event_id) COMMENT 'e' DISTRIBUTED BY HASH(event_id) BUCKETS 4;

    CREATE TABLE dwd_event_tags (
        event_id BIGINT COMMENT 'id',
        tag STRING COMMENT 'tag'
    ) DUPLICATE KEY(event_id) COMMENT 't' DISTRIBUTED BY HASH(event_id) BUCKETS 4;

    INSERT INTO dwd_event_tags (event_id, tag)
    SELECT o.event_id, t.tag
    FROM ods_events o
    LATERAL VIEW explode(o.tags) t AS tag;
    """
    stmts = parse_sql_text(sql)
    graph = build_lineage(stmts, build_catalog(stmts))
    assert any(
        e.source_table == "ods_events"
        and e.source_column == "tags"
        and e.target_table == "dwd_event_tags"
        and e.target_column == "tag"
        and e.edge_type == "DERIVED"
        for e in graph.column_edges
    )

    # Unqualified ambiguous impact lookup must fail explicitly rather than return 0 matches
    ambig_file = tmp_path / "ambig.sql"
    ambig_file.write_text(
        """
        CREATE TABLE ods.dwd_trade (id BIGINT, pay_amount DECIMAL(10, 2)) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 4;
        CREATE TABLE dwd.dwd_trade (id BIGINT, pay_amount DECIMAL(10, 2)) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 4;
        CREATE TABLE ads.out_a (total_amt DECIMAL(10, 2)) DUPLICATE KEY(total_amt) DISTRIBUTED BY HASH(total_amt) BUCKETS 2;
        INSERT INTO ads.out_a (total_amt) SELECT pay_amount FROM ods.dwd_trade;
        """,
        encoding="utf-8",
    )
    a_stmts = parse_sql_text(ambig_file.read_text(encoding="utf-8"))
    a_graph = build_lineage(a_stmts, build_catalog(a_stmts))
    with pytest.raises(AmbiguousTableError) as exc_info:
        analyze_impact(a_graph, "dwd_trade", target_column="pay_amount")
    assert set(exc_info.value.candidates) == {"dwd.dwd_trade", "ods.dwd_trade"}

    assert main(["impact", str(ambig_file), "--column", "dwd_trade.pay_amount"]) == 2
    err = capsys.readouterr().err
    assert "Ambiguous table reference" in err


def test_known_star_overflow_stops_without_inventing_columns_and_three_branch_union() -> None:
    sql = """
    CREATE TABLE dws_agg (
        user_id BIGINT COMMENT 'u',
        total DECIMAL(12, 2) COMMENT 't',
        dt DATE COMMENT 'dt'
    ) DUPLICATE KEY(user_id) COMMENT 'agg' DISTRIBUTED BY HASH(user_id) BUCKETS 4;

    CREATE TABLE dwd_src (
        order_id BIGINT COMMENT 'o',
        user_id BIGINT COMMENT 'u',
        pay_amount DECIMAL(12, 2) COMMENT 'p',
        dt DATE COMMENT 'dt'
    ) DUPLICATE KEY(order_id) COMMENT 'src' DISTRIBUTED BY HASH(order_id) BUCKETS 4;

    INSERT INTO dws_agg SELECT * FROM dwd_src;
    """
    stmts = parse_sql_text(sql)
    graph = build_lineage(stmts, build_catalog(stmts))
    # Known column count mismatch skips positional column lineage instead of inventing shifted/fake targets
    assert [e for e in graph.column_edges if e.target_table == "dws_agg"] == []
    assert any(t.source == "dwd_src" and t.target == "dws_agg" for t in graph.table_edges)
    assert any("dws_agg" in str(w.get("reason", "")) for w in graph.warnings)

    # 3-branch UNION ALL retains all sources with per-branch transform expressions
    union3_sql = """
    CREATE TABLE t1 (a1 INT) DUPLICATE KEY(a1) DISTRIBUTED BY HASH(a1) BUCKETS 2;
    CREATE TABLE t2 (a2 INT) DUPLICATE KEY(a2) DISTRIBUTED BY HASH(a2) BUCKETS 2;
    CREATE TABLE t3 (a3 INT) DUPLICATE KEY(a3) DISTRIBUTED BY HASH(a3) BUCKETS 2;
    CREATE TABLE dst (a INT) DUPLICATE KEY(a) DISTRIBUTED BY HASH(a) BUCKETS 2;
    INSERT INTO dst (a)
    SELECT a1 FROM t1
    UNION ALL
    SELECT a2 * 2 FROM t2
    UNION ALL
    SELECT a3 FROM t3;
    """
    u_stmts = parse_sql_text(union3_sql)
    u_graph = build_lineage(u_stmts, build_catalog(u_stmts))
    edge_map = {
        e.source_table: e.transform for e in u_graph.column_edges if e.target_table == "dst"
    }
    assert edge_map == {"t1": "a1", "t2": "a2 * 2", "t3": "a3"}

    # Mismatched UNION ALL (3 cols vs 4 cols / 2 cols) must emit warning and ZERO cross-mismatched column edges
    bad_union_sql = """
    CREATE TABLE s1 (a INT, b INT, c INT) DUPLICATE KEY(a) DISTRIBUTED BY HASH(a) BUCKETS 2;
    CREATE TABLE s2 (a INT, b INT, c INT, d INT) DUPLICATE KEY(a) DISTRIBUTED BY HASH(a) BUCKETS 2;
    CREATE TABLE dst_u (a INT, b INT, c INT) DUPLICATE KEY(a) DISTRIBUTED BY HASH(a) BUCKETS 2;
    INSERT INTO dst_u
    SELECT a, b, c FROM s1
    UNION ALL
    SELECT * FROM s2;
    """
    bu_stmts = parse_sql_text(bad_union_sql)
    bu_graph = build_lineage(bu_stmts, build_catalog(bu_stmts))
    assert [e for e in bu_graph.column_edges if e.target_table == "dst_u"] == []
    assert {e.source for e in bu_graph.table_edges if e.target == "dst_u"} == {"s1", "s2"}
    assert any("UNION branches" in str(w.get("reason", "")) for w in bu_graph.warnings)
