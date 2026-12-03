"""Tests for inline SQL suppressions (`lh-doctor` / `noqa`) and audit scorecard."""

from __future__ import annotations

import json

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.formatters import (
    compute_audit_scorecard,
    format_audit_json,
    format_audit_text,
)
from lakehouse_doctor.models import Diagnostic, Severity
from lakehouse_doctor.parser import parse_sql_text
from lakehouse_doctor.rules import run_audit

_BASE_DDL = """
CREATE TABLE ods_orders (
    order_id BIGINT COMMENT 'id',
    user_id VARCHAR(64) COMMENT 'uid',
    dt DATE COMMENT 'dt'
)
DUPLICATE KEY(order_id)
COMMENT 'orders'
PARTITION BY RANGE(dt) ()
DISTRIBUTED BY HASH(order_id) BUCKETS 4;

CREATE TABLE ods_users (
    id BIGINT COMMENT 'id',
    dt DATE COMMENT 'dt'
)
DUPLICATE KEY(id)
COMMENT 'users'
PARTITION BY RANGE(dt) ()
DISTRIBUTED BY HASH(id) BUCKETS 4;
"""


def test_disable_file_and_string_literal_guard() -> None:
    suppressed_sql = (
        "-- lh-doctor: disable-file=LH203\n"
        + _BASE_DDL
        + """
        SELECT o.order_id
        FROM ods_orders o
        JOIN ods_users u ON o.user_id = u.id;
        """
    )
    stmts = parse_sql_text(suppressed_sql)
    diags = run_audit(stmts, build_catalog(stmts))
    rids = {d.rule_id for d in diags}
    assert "LH203" not in rids
    # Non-listed rule LH202 (missing partition filter) must still fire
    assert "LH202" in rids

    disable_all_sql = (
        "-- lh-doctor: disable-file\n"
        + _BASE_DDL
        + "\nSELECT * FROM ods_orders;"
    )
    stmts_all = parse_sql_text(disable_all_sql)
    assert run_audit(stmts_all, build_catalog(stmts_all)) == []

    # Directive inside string literal must NOT suppress rules
    literal_sql = (
        _BASE_DDL
        + """
        SELECT o.order_id, '-- lh-doctor: disable-file' AS fake_directive
        FROM ods_orders o
        JOIN ods_users u ON o.user_id = u.id AND o.dt = u.dt
        WHERE o.dt = '2026-12-01';
        """
    )
    stmts_lit = parse_sql_text(literal_sql)
    diags_lit = run_audit(stmts_lit, build_catalog(stmts_lit))
    assert any(d.rule_id == "LH203" for d in diags_lit)


def test_inline_standalone_next_line_noqa_and_block_comments() -> None:
    # Inline disable only suppresses its own line, not subsequent lines in the same statement
    inline_sql = (
        _BASE_DDL
        + """
        SELECT o.order_id
        FROM ods_orders o
        WHERE o.user_id LIKE '%vip' -- lh-doctor: disable=LH209
          AND o.dt + 1 > '2026-12-01';
        """
    )
    stmts_inline = parse_sql_text(inline_sql)
    rids_inline = {d.rule_id for d in run_audit(stmts_inline, build_catalog(stmts_inline))}
    assert "LH209" not in rids_inline
    assert "LH201" in rids_inline

    # Standalone preceding comment disables listed rules on the next statement
    standalone_sql = (
        _BASE_DDL
        + """
        -- lh-doctor: disable=LH201,LH202
        SELECT o.order_id
        FROM ods_orders o
        WHERE DATE(o.dt) = '2026-12-01';
        """
    )
    stmts_st = parse_sql_text(standalone_sql)
    rids_st = {d.rule_id for d in run_audit(stmts_st, build_catalog(stmts_st))}
    assert "LH201" not in rids_st
    assert "LH202" not in rids_st

    # disable-next-line + noqa + block comment variants
    mixed_sql = (
        _BASE_DDL
        + """
        -- lh-doctor: disable-next-line=LH202
        SELECT order_id FROM ods_orders;

        SELECT order_id
        FROM ods_orders
        WHERE o.user_id LIKE '%vip'; -- noqa: LH209,LH202

        SELECT * FROM ods_orders; -- noqa

        SELECT o.order_id
        FROM ods_orders o
        JOIN ods_users u ON o.user_id = u.id AND o.dt = u.dt /* lh-doctor: disable=LH203 */
        WHERE o.dt = '2026-12-01';
        """
    )
    stmts_mix = parse_sql_text(mixed_sql)
    diags_mix = run_audit(stmts_mix, build_catalog(stmts_mix))
    assert not any(d.rule_id == "LH209" for d in diags_mix)
    assert not any(d.rule_id == "LH202" for d in diags_mix)
    assert not any(d.rule_id == "LH203" for d in diags_mix)
    assert not any(d.rule_id == "LH204" for d in diags_mix)


def test_audit_scorecard_computation_and_outputs() -> None:
    diags = [
        Diagnostic("LH001", Severity.CRITICAL, "t", "m", "s", "a.sql", 1),
        Diagnostic("LH101", Severity.WARNING, "t", "m", "s", "a.sql", 2),
        Diagnostic("LH203", Severity.CRITICAL, "t", "m", "s", "a.sql", 3),
        Diagnostic("LH205", Severity.INFO, "t", "m", "s", "a.sql", 4),
        Diagnostic("LE001", Severity.WARNING, "t", "m", "s", "a.sql", 5),
    ]
    sc = compute_audit_scorecard(diags)
    # 100 - 2*15 - 2*5 - 1*1 = 59 -> Grade D
    assert sc["score"] == 59
    assert sc["grade"] == "D"
    assert sc["by_category"] == {
        "syntax": 1,
        "ddl_modeling": 1,
        "dml_query": 2,
        "online_explain": 1,
    }

    payload = json.loads(format_audit_json(diags, 1, 2))
    assert payload["summary"]["scorecard"] == sc

    txt = format_audit_text(diags, 1, 2)
    assert "Health Score: 59/100 (Grade D) - heuristic summary" in txt
