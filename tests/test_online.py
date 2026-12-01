"""Tests for optional read-only online FE catalog backfill (`--dsn`)."""

from __future__ import annotations

import pytest

from lakehouse_doctor.catalog import build_catalog
from lakehouse_doctor.cli import main
from lakehouse_doctor.online import (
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
