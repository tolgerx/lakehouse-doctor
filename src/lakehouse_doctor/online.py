"""Optional read-only live FE metadata catalog backfill over MySQL protocol."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlparse

from sqlglot import exp

from .catalog import parse_table_ddl
from .models import Catalog, Diagnostic, ParsedStatement, Severity, format_table_ref
from .parser import parse_sql_text
from .sql_scanner import has_unquoted_semicolon
from .template_preprocessor import preprocess_sql_templates

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9_$.-]+$")
_UNQUOTED_TMPL_IDENT_RE = re.compile(r"(?<!['\"`])\b__lh_var__\b(?!['\"`])")
_STANDALONE_TMPL_COND_RE = re.compile(
    r"\b(?:WHERE|AND|OR)\s+'__lh_var__'(?=\s*(?:AND|OR|GROUP|HAVING|ORDER|LIMIT|UNION|;|$))",
    re.IGNORECASE,
)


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


def verify_online_connection(
    dsn: str,
    connection_factory: Callable[..., Any] | None = None,
) -> None:
    """Verify read-only connectivity to Doris/StarRocks FE even when 0 tables need backfill."""
    info = parse_dsn(dsn)
    if connection_factory is None:
        try:
            import pymysql  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Online catalog mode requires `pymysql`. Install with: pip install 'lakehouse-doctor[online]'"
            ) from exc
        connection_factory = pymysql.connect

    conn = connection_factory(
        host=info.host,
        port=info.port,
        user=info.user,
        password=info.password,
        database=info.database,
        connect_timeout=5,
        read_timeout=10,
    )
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchall()
    finally:
        conn.close()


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
                try:
                    quoted = _quote_table_ref(tbl)
                    cursor.execute(f"SHOW CREATE TABLE {quoted}")
                    res = cursor.fetchone()
                except Exception:
                    if tables is not None:
                        continue
                    raise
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
                        parts = [p.strip("`\" ") for p in tbl.split(".") if p.strip("`\" ")]
                        if not schema.catalog_name and len(parts) >= 3:
                            schema.catalog_name = parts[-3]
                        if not schema.database:
                            schema.database = parts[-2] if len(parts) >= 2 else info.database
                        catalog.add(schema)
    finally:
        conn.close()

    return catalog


def collect_missing_table_refs(
    statements: list[ParsedStatement],
    catalog: Catalog,
) -> list[str]:
    """Return sorted unique table references referenced in `statements` that are missing from `catalog`."""
    missing: set[str] = set()
    for stmt in statements:
        if stmt.expression is None or parse_table_ddl(stmt) is not None:
            continue
        skip_nodes: set[int] = set()
        if isinstance(stmt.expression, (exp.Create, exp.Drop)):
            target = stmt.expression.this
            if isinstance(target, exp.Schema):
                target = target.this
            if isinstance(target, exp.Table):
                skip_nodes.add(id(target))

        cte_names = {
            cte.alias_or_name.lower()
            for cte in stmt.expression.find_all(exp.CTE)
            if cte.alias_or_name
        }
        for tbl in stmt.expression.find_all(exp.Table):
            if id(tbl) in skip_nodes or not tbl.name:
                continue
            if not tbl.db and not tbl.catalog and tbl.name.lower() in cte_names:
                continue
            ref = format_table_ref(tbl)
            if "__lh_var__" in ref:
                continue
            _, status, _ = catalog.resolve_in_context(
                ref,
                default_catalog=stmt.default_catalog,
                default_database=stmt.default_database,
            )
            if status == "missing":
                if "." not in ref and stmt.default_database:
                    missing.add(f"{stmt.default_database}.{ref}")
                else:
                    missing.add(ref)
    return sorted(missing)


def merge_catalogs(local_catalog: Catalog, online_catalog: Catalog) -> Catalog:
    """Merge online FE catalog with local DDL catalog (local DDL takes precedence per qualified scope)."""
    merged = Catalog()
    for schema in online_catalog.all_tables():
        merged.add(schema)
    for schema in local_catalog.all_tables():
        local_key = schema.full_name.lower()
        if local_key in merged.tables:
            del merged.tables[local_key]
        elif not schema.database and not schema.catalog_name:
            # Unscoped local DDL overrides unique online table sharing the bare name
            bare = schema.name.lower()
            matches = [
                key
                for key, existing in merged.tables.items()
                if existing.name.lower() == bare and existing.source_file.startswith("online://")
            ]
            if len(matches) == 1:
                del merged.tables[matches[0]]
        merged.add(schema)
    merged.schema_conflicts = [*local_catalog.schema_conflicts, *online_catalog.schema_conflicts]
    return merged


def _has_unquoted_semicolon(sql: str) -> bool:
    """Return True if `sql` contains `;` outside string literals, quoted identifiers, and comments."""
    return has_unquoted_semicolon(sql)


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
    if not body or _has_unquoted_semicolon(body):
        return False
    return not (_UNQUOTED_TMPL_IDENT_RE.search(body) or _STANDALONE_TMPL_COND_RE.search(body))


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
