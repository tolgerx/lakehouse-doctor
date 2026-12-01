"""Optional read-only live FE metadata catalog backfill over MySQL protocol."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlparse

from sqlglot import exp

from .catalog import parse_table_ddl
from .models import Catalog, Diagnostic, ParsedStatement, Severity
from .parser import parse_sql_text
from .template_preprocessor import preprocess_sql_templates

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9_$.-]+$")


@dataclass(frozen=True, slots=True)
class ParsedDsn:
    """Parsed MySQL-compatible Doris/StarRocks FE connection details."""

    host: str
    port: int
    user: str
    password: str
    database: str


def parse_dsn(dsn: str) -> ParsedDsn:
    """Parse `mysql://user:password@host:port/database` (default port 9030)."""
    parsed = urlparse(dsn.strip())
    if parsed.scheme.lower() not in {"mysql", "doris", "starrocks"}:
        raise ValueError(
            "Unsupported DSN scheme; expected `mysql://user:pass@host:9030/db`."
        )
    if not parsed.hostname:
        raise ValueError("DSN is missing hostname.")
    database = parsed.path.lstrip("/")
    if not database:
        raise ValueError("DSN is missing target database name (e.g. `/ecommerce_dw`).")

    return ParsedDsn(
        host=parsed.hostname,
        port=parsed.port or 9030,
        user=unquote(parsed.username or "root"),
        password=unquote(parsed.password or ""),
        database=database,
    )


def sanitize_dsn(dsn: str) -> str:
    """Redact credentials from a DSN before logging or error reporting."""
    try:
        parsed = urlparse(dsn.strip())
        if not parsed.hostname:
            return "<invalid-dsn>"
        user = parsed.username or "user"
        port = f":{parsed.port}" if parsed.port else ""
        auth = f"{user}:***@" if parsed.password is not None else f"{user}@"
        return f"{parsed.scheme}://{auth}{parsed.hostname}{port}{parsed.path}"
    except Exception:
        return "<invalid-dsn>"


def _quote_table_ref(table_name: str) -> str:
    cleaned = table_name.strip("`\" ")
    if not _SAFE_IDENT_RE.match(cleaned):
        raise ValueError(f"Unsafe table identifier: {table_name!r}")
    return ".".join(f"`{part}`" for part in cleaned.split("."))


def fetch_online_catalog(
    dsn: str,
    tables: list[str] | None = None,
    connection_factory: Callable[..., Any] | None = None,
) -> Catalog:
    """Connect read-only to a Doris/StarRocks FE and build a `Catalog` via `SHOW CREATE TABLE`."""
    info = parse_dsn(dsn)
    if connection_factory is None:
        try:
            import pymysql  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Online catalog mode requires `pymysql`. Install with: pip install 'lakehouse-doctor[online]'"
            ) from exc
        connection_factory = pymysql.connect

    catalog = Catalog()
    conn = connection_factory(
        host=info.host,
        port=info.port,
        user=info.user,
        password=info.password,
        database=info.database,
        connect_timeout=5,
        read_timeout=15,
    )
    try:
        with conn.cursor() as cursor:
            target_tables = list(tables) if tables is not None else []
            if tables is None:
                cursor.execute("SHOW TABLES")
                for row in cursor.fetchall():
                    if row and row[0]:
                        target_tables.append(str(row[0]))

            for tbl in target_tables:
                quoted = _quote_table_ref(tbl)
                cursor.execute(f"SHOW CREATE TABLE {quoted}")
                res = cursor.fetchone()
                if not res or len(res) < 2 or not res[1]:
                    continue
                ddl_sql = str(res[1])
                if not ddl_sql.rstrip().endswith(";"):
                    ddl_sql += ";"
                stmts = parse_sql_text(
                    ddl_sql,
                    file_path=f"online://{info.host}:{info.port}/{info.database}/{tbl}",
                )
                for stmt in stmts:
                    schema = parse_table_ddl(stmt)
                    if schema is not None:
                        if not schema.database:
                            schema.database = info.database
                        catalog.add(schema)
    finally:
        conn.close()

    return catalog


def merge_catalogs(local_catalog: Catalog, online_catalog: Catalog) -> Catalog:
    """Merge online FE catalog with local DDL catalog (local DDL takes precedence)."""
    merged = Catalog()
    for schema in online_catalog.all_tables():
        merged.add(schema)
    for schema in local_catalog.all_tables():
        # Remove any online entry sharing the same bare table name if local omits db
        bare = schema.name.lower()
        to_drop = [
            key
            for key, existing in merged.tables.items()
            if existing.name.lower() == bare and existing.source_file.startswith("online://")
        ]
        for key in to_drop:
            del merged.tables[key]
        merged.add(schema)
    return merged


def _has_unquoted_semicolon(sql: str) -> bool:
    """Return True if `sql` contains `;` outside string literals, quoted identifiers, and comments."""
    in_single = False
    in_double = False
    in_backtick = False
    in_line_comment = False
    in_block_comment = False
    i = 0
    n = len(sql)

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_single:
            if ch == "\\" and nxt:
                i += 2
                continue
            if ch == "'" and nxt == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and nxt:
                i += 2
                continue
            if ch == '"' and nxt == '"':
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_backtick:
            if ch == "`":
                in_backtick = False
            i += 1
            continue

        if ch == "-" and nxt == "-":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "`":
            in_backtick = True
            i += 1
            continue
        if ch == ";":
            return True
        i += 1
    return False


def _prepare_explain_sql(raw_sql: str) -> str:
    sanitized, _ = preprocess_sql_templates(raw_sql)
    cleaned = sanitized.strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].rstrip()
    return cleaned


def _is_explainable_readonly(stmt: ParsedStatement) -> bool:
    """Return True if `stmt` is a safe single SELECT/UNION/Subquery/INSERT-SELECT for EXPLAIN."""
    if stmt.expression is None or stmt.parse_error is not None or parse_table_ddl(stmt) is not None:
        return False

    expr = stmt.expression
    is_query = isinstance(expr, (exp.Select, exp.Union, exp.Subquery))
    is_insert_select = isinstance(expr, exp.Insert) and isinstance(
        expr.expression, (exp.Select, exp.Union, exp.Subquery)
    )
    if not (is_query or is_insert_select):
        return False

    body = _prepare_explain_sql(stmt.sql)
    return bool(body) and not _has_unquoted_semicolon(body)


def explain_statements_online(
    dsn: str,
    statements: list[ParsedStatement],
    connection_factory: Callable[..., Any] | None = None,
) -> list[Diagnostic]:
    """Run read-only FE `EXPLAIN` checks on eligible SELECT / INSERT-SELECT statements."""
    explainable = [stmt for stmt in statements if _is_explainable_readonly(stmt)]
    if not explainable:
        return []

    info = parse_dsn(dsn)
    if connection_factory is None:
        try:
            import pymysql  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Online EXPLAIN mode requires `pymysql`. Install with: pip install 'lakehouse-doctor[online]'"
            ) from exc
        connection_factory = pymysql.connect

    conn = connection_factory(
        host=info.host,
        port=info.port,
        user=info.user,
        password=info.password,
        database=info.database,
        connect_timeout=5,
        read_timeout=15,
    )
    diagnostics: list[Diagnostic] = []
    try:
        with conn.cursor() as cursor:
            for stmt in explainable:
                if stmt.suppressions is not None and stmt.suppressions.is_suppressed(
                    "LE001", stmt.start_line, stmt.start_line
                ):
                    continue
                body = _prepare_explain_sql(stmt.sql)
                try:
                    cursor.execute(f"EXPLAIN {body}")
                    cursor.fetchall()
                except Exception as exc:
                    snippet = stmt.sql.splitlines()[0][:120] if stmt.sql else ""
                    diagnostics.append(
                        Diagnostic(
                            rule_id="LE001",
                            severity=Severity.CRITICAL,
                            title="Online FE EXPLAIN validation failed",
                            message=str(exc),
                            suggestion=(
                                "Fix the SQL or metadata issue reported by the Doris/StarRocks FE optimizer "
                                "before deploying."
                            ),
                            file_path=stmt.file_path,
                            line=stmt.start_line,
                            sql_snippet=snippet,
                        )
                    )
    finally:
        conn.close()

    return diagnostics
