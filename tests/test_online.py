"""Tests for optional read-only online FE catalog backfill (`--dsn`)."""

from __future__ import annotations

import json

import pytest

import lakehouse_doctor.cli as cli
from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.cli import main
from lakehouse_doctor.online import (
    explain_statements_online,
    explain_statements_with_report,
    fetch_online_catalog,
    merge_catalogs,
    parse_dsn,
    sanitize_dsn,
)
from lakehouse_doctor.parser import parse_sql_text
from lakehouse_doctor.rules import run_audit


class _FakeCursor:
    def __init__(self, ddls: dict[str, str]) -> None:
        self._ddls = ddls
        self._result: list[tuple[str, ...]] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str) -> None:
        if sql.strip().upper() == "SHOW TABLES":
            self._result = [(name,) for name in self._ddls]
        elif sql.strip().upper().startswith("SHOW CREATE TABLE"):
            tbl = sql.split("SHOW CREATE TABLE", 1)[1].strip().strip("`")
            ddl = self._ddls.get(tbl, "")
            self._result = [(tbl, ddl)] if ddl else []

    def fetchall(self) -> list[tuple[str, ...]]:
        return self._result

    def fetchone(self) -> tuple[str, ...] | None:
        return self._result[0] if self._result else None


class _FakeConnection:
    def __init__(self, ddls: dict[str, str]) -> None:
        self._ddls = ddls
        self.closed = False

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._ddls)

    def close(self) -> None:
        self.closed = True


def test_parse_and_sanitize_dsn() -> None:
    info = parse_dsn("mysql://readonly_user:s3cr3t%21@fe.example.com:9030/ecommerce_dw")
    assert info.host == "fe.example.com"
    assert info.port == 9030
    assert info.user == "readonly_user"
    assert info.password == "s3cr3t!"
    assert info.database == "ecommerce_dw"

    redacted = sanitize_dsn("mysql://readonly_user:supersecret@fe.example.com:9030/ecommerce_dw")
    assert "supersecret" not in redacted
    assert "readonly_user:***@fe.example.com:9030/ecommerce_dw" in redacted

    with pytest.raises(ValueError):
        parse_dsn("postgres://user:pass@host/db")


def test_fetch_and_merge_online_catalog_enables_schema_audit() -> None:
    remote_ddls = {
        "ods_orders": (
            "CREATE TABLE `ods_orders` (\n"
            "  `order_id` bigint NOT NULL,\n"
            "  `user_id` varchar(64) NOT NULL,\n"
            "  `dt` date NOT NULL\n"
            ") ENGINE=OLAP\n"
            "DUPLICATE KEY(`order_id`)\n"
            "PARTITION BY RANGE(`dt`) ()\n"
            "DISTRIBUTED BY HASH(`order_id`) BUCKETS 8"
        ),
        "ods_users": (
            "CREATE TABLE `ods_users` (\n"
            "  `id` bigint NOT NULL,\n"
            "  `dt` date NOT NULL\n"
            ") ENGINE=OLAP\n"
            "DUPLICATE KEY(`id`)\n"
            "PARTITION BY RANGE(`dt`) ()\n"
            "DISTRIBUTED BY HASH(`id`) BUCKETS 8"
        ),
    }

    fake_conn = _FakeConnection(remote_ddls)
    online_cat = fetch_online_catalog(
        "mysql://ro:pwd@127.0.0.1:9030/ecommerce_dw",
        connection_factory=lambda **kwargs: fake_conn,
    )
    assert fake_conn.closed
    assert len(online_cat.tables) == 2

    # Local repo only contains a modified DML + an overridden ods_users DDL
    local_sql = """
    CREATE TABLE ods_users (
        id BIGINT COMMENT 'local override',
        dt DATE COMMENT 'dt'
    )
    DUPLICATE KEY(id)
    COMMENT 'local'
    PARTITION BY RANGE(dt) ()
    DISTRIBUTED BY HASH(id) BUCKETS 4;

    SELECT o.order_id
    FROM ods_orders o
    JOIN ods_users u ON o.user_id = u.id AND o.dt = u.dt
    WHERE o.dt = '2026-12-01';
    """
    stmts = parse_sql_text(local_sql)
    local_cat = build_catalog(stmts)
    merged = merge_catalogs(local_cat, online_cat)

    # Local overrides ods_users; online backfills ods_orders
    assert merged.get("ods_users").comment == "local"
    assert merged.get("ods_orders").source_file.startswith("online://")

    diags = run_audit(stmts, merged)
    assert any(d.rule_id == "LH203" for d in diags)


def test_cli_dsn_redacts_password_on_error(tmp_path, capsys) -> None:
    sql_file = tmp_path / "q.sql"
    sql_file.write_text("SELECT 1;", encoding="utf-8")
    code = main(["audit", str(sql_file), "--dsn", "postgres://user:my_secret_pw@127.0.0.1/db"])
    assert code == 2
    err = capsys.readouterr().err
    assert "my_secret_pw" not in err


class _ExplainFakeCursor:
    def __init__(self, executed: list[str]) -> None:
        self._executed = executed

    def __enter__(self) -> _ExplainFakeCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str) -> None:
        self._executed.append(sql)
        if sql == "USE `missing_db`":
            raise RuntimeError("Unknown database")
        if "broken_col" in sql:
            raise RuntimeError("Unknown column 'broken_col' in 'field list'")

    def fetchall(self) -> list[tuple[str, ...]]:
        return [("PLAN FRAGMENT 0",)]


class _ExplainFakeConnection:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.closed = False

    def cursor(self) -> _ExplainFakeCursor:
        return _ExplainFakeCursor(self.executed)

    def close(self) -> None:
        self.closed = True


def test_explain_statements_online_and_cli_guard(tmp_path, capsys) -> None:
    sql = """
    CREATE TABLE ods_a (id BIGINT) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 4;

    SELECT id FROM ods_a WHERE id = ${id};

    INSERT INTO ods_a
    SELECT broken_col FROM ods_a;

    -- lh-doctor: disable=LE001
    INSERT INTO ods_a
    SELECT broken_col FROM ods_a;

    DROP TABLE ods_a;
    DELETE FROM ods_a WHERE id = 1;
    """
    stmts = parse_sql_text(sql, file_path="q.sql")
    fake_conn = _ExplainFakeConnection()

    diags = explain_statements_online(
        "mysql://ro:pwd@127.0.0.1:9030/db",
        stmts,
        connection_factory=lambda **kwargs: fake_conn,
    )
    assert fake_conn.closed
    assert len(diags) == 1
    assert diags[0].rule_id == "LE001"
    assert "broken_col" in diags[0].message

    from lakehouse_doctor.formatters import format_audit_sarif

    sarif = json.loads(format_audit_sarif(diags))
    sarif_rule_ids = {r["id"] for r in sarif["runs"][0]["tool"]["driver"]["rules"]}
    assert "LE001" in sarif_rule_ids

    # Must only run EXPLAIN, never DDL/DROP/DELETE or stacked statements
    assert all(cmd.startswith("EXPLAIN ") for cmd in fake_conn.executed)
    assert not any(
        "DROP" in cmd or "DELETE" in cmd or "CREATE" in cmd for cmd in fake_conn.executed
    )

    # Raw semicolon inside a single statement must be rejected
    stacked = parse_sql_text("SELECT 1", file_path="bad.sql")[0]
    stacked.sql = "SELECT 1; DROP TABLE ods_a"
    conn2 = _ExplainFakeConnection()
    assert (
        explain_statements_online(
            "mysql://ro:pwd@127.0.0.1:9030/db",
            [stacked],
            connection_factory=lambda **kwargs: conn2,
        )
        == []
    )
    assert conn2.executed == []

    # CLI --explain without --dsn exits with code 2
    f = tmp_path / "ok.sql"
    f.write_text("SELECT 1;", encoding="utf-8")
    assert main(["audit", str(f), "--explain"]) == 2
    assert "--dsn" in capsys.readouterr().err

    # CLI --dsn with 0 missing tables still verifies FE connectivity (unreachable FE -> exit 2, password redacted)
    assert main(["audit", str(f), "--dsn", "mysql://ro:top_secret_pw@127.0.0.1:1/db"]) == 2
    err_unreach = capsys.readouterr().err
    assert "top_secret_pw" not in err_unreach


def test_explain_uses_statement_namespace_and_keeps_plans() -> None:
    statements = [
        *parse_sql_text(
            "USE CATALOG hive; USE sales; SELECT id FROM orders; "
            "SELECT id FROM orders WHERE id = ${id}; "
            "SELECT id FROM orders WHERE dt = '$[yyyyMMdd-1]'; "
            "SELECT id FROM orders LIMIT ${limit_rows}; "
            "SELECT id FROM `orders_${suffix}`; "
            "SELECT id FROM orders WHERE id = ?;",
            file_path="sales.sql",
        ),
        *parse_sql_text("SELECT 2;", file_path="default.sql"),
        *parse_sql_text(
            "SET CATALOG lakes; SELECT id FROM db.orders; SELECT id FROM orders;",
            file_path="lake.sql",
        ),
        *parse_sql_text("USE missing_db; SELECT 3;", file_path="missing.sql"),
    ]
    connections = []

    def connect(**kwargs):
        assert kwargs["database"] == "home"
        conn = _ExplainFakeConnection()
        connections.append(conn)
        return conn

    report = explain_statements_with_report(
        "starrocks://ro:pwd@127.0.0.1:9030/home",
        statements,
        connection_factory=connect,
    )

    assert [conn.executed for conn in connections] == [
        ["USE `hive`.`sales`", "EXPLAIN SELECT id FROM orders"],
        ["EXPLAIN SELECT 2"],
        ["SET CATALOG `lakes`", "EXPLAIN SELECT id FROM db.orders"],
        ["USE `missing_db`"],
    ]
    assert all(conn.closed for conn in connections)
    assert [plan["plan"] for plan in report.plans] == ["PLAN FRAGMENT 0"] * 3
    assert [plan["database"] for plan in report.plans] == ["sales", "home", None]
    assert len(report.skipped) == 6
    assert report.skipped[-1]["reason"].startswith("Select a database")
    assert len(report.diagnostics) == 1 and "Unknown database" in report.diagnostics[0].message


def test_cli_explain_exposes_the_plan_and_skips_in_json(tmp_path, capsys, monkeypatch) -> None:
    path = tmp_path / "explain.sql"
    path.write_text("SELECT 1; SELECT ${dynamic};", encoding="utf-8")
    conn = _ExplainFakeConnection()
    monkeypatch.setattr(cli, "verify_online_connection", lambda _: None)
    monkeypatch.setattr(
        cli,
        "explain_statements_with_report",
        lambda dsn, statements: explain_statements_with_report(
            dsn, statements, connection_factory=lambda **_: conn
        ),
    )
    assert (
        main(
            [
                "audit",
                str(path),
                "--explain",
                "--format",
                "json",
                "--dsn",
                "mysql://ro@127.0.0.1/home",
                "--strict-coverage",
            ]
        )
        == 1
    )
    coverage = json.loads(capsys.readouterr().out)["coverage"]
    assert coverage["complete"] is False
    payload = coverage["online_explain"]
    assert payload["succeeded"] == 1 and payload["failed"] == 0
    assert payload["plans"][0]["plan"] == "PLAN FRAGMENT 0"
    assert len(payload["skipped"]) == 1

    from lakehouse_doctor.online import verify_online_connection

    probe_conn = _ExplainFakeConnection()
    verify_online_connection(
        "mysql://ro:pwd@127.0.0.1:9030/db",
        connection_factory=lambda **kwargs: probe_conn,
    )
    assert probe_conn.closed
    assert probe_conn.executed == ["SELECT 1"]
