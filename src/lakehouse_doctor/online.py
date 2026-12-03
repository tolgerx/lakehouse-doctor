"""Optional read-only live FE metadata catalog backfill over MySQL protocol."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import groupby
from typing import Any
from urllib.parse import unquote, urlparse

from sqlglot import exp

from .catalog import parse_table_ddl
from .models import Catalog, Diagnostic, ParsedStatement, Severity, format_table_ref
from .parser import parse_sql_text
from .sql_scanner import has_unquoted_semicolon
from .template_preprocessor import is_template_value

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
        raise ValueError("Unsupported DSN scheme; expected `mysql://user:pass@host:9030/db`.")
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
    cleaned = table_name.strip('`" ')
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
                        parts = [p.strip('`" ') for p in tbl.split(".") if p.strip('`" ')]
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


@dataclass(slots=True)
class OnlineExplainReport:
    diagnostics: list[Diagnostic] = field(default_factory=list)
    plans: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "succeeded": len(self.plans),
            "failed": len(self.diagnostics),
            "skipped": self.skipped,
            "plans": self.plans,
        }


def _is_explainable_readonly(stmt: ParsedStatement) -> bool:
    expr = stmt.expression
    if expr is None or stmt.parse_error is not None or parse_table_ddl(stmt) is not None:
        return False
    query = expr.expression if isinstance(expr, exp.Insert) else expr
    return isinstance(query, (exp.Select, exp.SetOperation, exp.Subquery))


def _explain_skip_reason(stmt: ParsedStatement, body: str) -> str | None:
    if (
        not body
        or has_unquoted_semicolon(body)
        or has_unquoted_semicolon(stmt.sql.strip().removesuffix(";"))
    ):
        return "Expected a single SQL statement."
    assert stmt.expression is not None
    if stmt.dropped_template_branch_lines or any(
        isinstance(node, (exp.Placeholder, exp.Parameter))
        or (isinstance(node, exp.Identifier) and is_template_value(node.this.lower()))
        or (isinstance(node, exp.Literal) and node.is_string and is_template_value(node.this))
        for node in stmt.expression.walk()
    ):
        return "Render template variables or bind parameters before requesting an online plan."
    if stmt.default_catalog and not stmt.default_database:
        ast = stmt.get_ast_index()
        if any(
            not table.db and table.name.lower() not in ast.cte_names
            for table in ast.tables
            if table.name
        ):
            return "Select a database in the active catalog or qualify the table names."
    return None


def _select_explain_namespace(
    cursor: Any,
    dsn_scheme: str,
    connection_database: str,
    catalog: str | None,
    database: str | None,
) -> None:
    if database:
        dsn_catalog, _, _ = connection_database.rpartition(".")
        namespace = ".".join(part for part in (catalog or dsn_catalog, database) if part)
        if namespace != connection_database:
            cursor.execute(f"USE {_quote_table_ref(namespace)}")
    elif catalog:
        ident = _quote_table_ref(catalog)
        if dsn_scheme == "starrocks":
            cursor.execute(f"SET CATALOG {ident}")
        elif dsn_scheme == "doris":
            cursor.execute(f"SWITCH {ident}")
        else:
            try:
                cursor.execute(f"SWITCH {ident}")
            except Exception:
                cursor.execute(f"SET CATALOG {ident}")


def explain_statements_with_report(
    dsn: str,
    statements: list[ParsedStatement],
    connection_factory: Callable[..., Any] | None = None,
) -> OnlineExplainReport:
    """Return read-only FE validation errors, successful plans, and skipped SQL."""
    report = OnlineExplainReport()
    pending: list[tuple[ParsedStatement, str]] = []
    for stmt in statements:
        if not _is_explainable_readonly(stmt):
            continue
        body = (stmt.sanitized_sql or stmt.sql).strip().removesuffix(";").rstrip()
        reason = _explain_skip_reason(stmt, body)
        if stmt.suppressions is not None and stmt.suppressions.is_suppressed(
            "LE001", stmt.start_line, stmt.start_line, stmt.end_line
        ):
            reason = "Suppressed by an LE001 directive."
        if reason:
            report.skipped.append(
                {"file_path": stmt.file_path, "line": stmt.start_line, "reason": reason}
            )
        else:
            pending.append((stmt, body))

    if not pending:
        return report

    info = parse_dsn(dsn)
    dsn_scheme = urlparse(dsn).scheme.lower()
    if connection_factory is None:
        try:
            import pymysql  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Online EXPLAIN mode requires `pymysql`. Install with: pip install 'lakehouse-doctor[online]'"
            ) from exc
        connection_factory = pymysql.connect

    # Each group starts from the DSN context, including groups with no USE in their source file.
    for (catalog, database), group in groupby(
        pending, key=lambda item: (item[0].default_catalog, item[0].default_database)
    ):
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
                namespace_error = None
                try:
                    _select_explain_namespace(cursor, dsn_scheme, info.database, catalog, database)
                except Exception as exc:
                    namespace_error = f"Could not select the statement namespace: {exc}"
                for stmt, body in group:
                    error = namespace_error
                    rows = ()
                    if error is None:
                        try:
                            cursor.execute(f"EXPLAIN {body}")
                            rows = cursor.fetchall()
                        except Exception as exc:
                            error = str(exc)
                    if error is not None:
                        if info.password:
                            error = error.replace(info.password, "***")
                        report.diagnostics.append(
                            Diagnostic(
                                rule_id="LE001",
                                severity=Severity.CRITICAL,
                                title="Online FE EXPLAIN validation failed",
                                message=error,
                                suggestion="Fix the SQL or metadata issue reported by the Doris/StarRocks FE optimizer before deploying.",
                                file_path=stmt.file_path,
                                line=stmt.start_line,
                                sql_snippet=stmt.sql.splitlines()[0][:120],
                                baseline_context=(catalog or "", database or "", body),
                            )
                        )
                    else:
                        report.plans.append(
                            {
                                "file_path": stmt.file_path,
                                "line": stmt.start_line,
                                "catalog": catalog,
                                "database": database or (None if catalog else info.database),
                                "plan": "\n".join(
                                    "\t".join(str(cell) if cell is not None else "" for cell in row)
                                    for row in rows
                                ),
                            }
                        )
        finally:
            conn.close()

    return report


def explain_statements_online(
    dsn: str,
    statements: list[ParsedStatement],
    connection_factory: Callable[..., Any] | None = None,
) -> list[Diagnostic]:
    """Return the diagnostics from read-only FE EXPLAIN validation."""
    return explain_statements_with_report(dsn, statements, connection_factory).diagnostics
