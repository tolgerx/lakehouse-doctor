"""SQL file discovery, statement splitting with exact line tracking, and sqlglot parsing."""

from __future__ import annotations

import fnmatch
import logging
import re
from pathlib import Path, PurePosixPath

import sqlglot
from sqlglot import exp

from .models import ParsedStatement
from .suppressions import parse_suppressions, strip_non_hint_comments
from .template_preprocessor import normalize_engine_syntax, preprocess_sql_templates

logging.getLogger("sqlglot").setLevel(logging.ERROR)

_PAIMON_FLINK_HINT = re.compile(
    r"('connector'\s*=|NOT\s+ENFORCED|WATERMARK\s+FOR|PARTITIONED\s+BY)",
    re.IGNORECASE,
)
_DORIS_SR_HINT = re.compile(
    r"\b(DUPLICATE\s+KEY|UNIQUE\s+KEY|AGGREGATE\s+KEY|DISTRIBUTED\s+BY|BUCKETS)\b",
    re.IGNORECASE,
)


def _is_excluded(rel_posix: str, exclude_patterns: list[str] | None) -> bool:
    if not exclude_patterns:
        return False
    posix_path = PurePosixPath(rel_posix)
    for pat in exclude_patterns:
        cleaned = pat.strip().lstrip("./")
        if not cleaned:
            continue
        if fnmatch.fnmatch(rel_posix, cleaned) or posix_path.match(cleaned):
            return True
    return False


def discover_sql_files(
    target: str | Path,
    exclude_patterns: list[str] | None = None,
) -> list[Path]:
    """Discover `.sql` files from a file or directory path in deterministic order."""
    path = Path(target)
    if not path.exists():
        raise FileNotFoundError(f"Path not found: {target}")
    if path.is_file():
        return [path]
    files: list[Path] = []
    for p in sorted(path.rglob("*.sql")):
        if not p.is_file():
            continue
        rel = p.relative_to(path).as_posix()
        if not _is_excluded(rel, exclude_patterns):
            files.append(p)
    return files


def _strip_leading_comments_and_ws(text: str, base_line: int) -> tuple[str, int]:
    """Strip leading whitespace and SQL comments while advancing the 1-based line number."""
    i = 0
    n = len(text)
    line = base_line

    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            if ch == "\n":
                line += 1
            i += 1
            continue
        if text.startswith("--", i):
            nl = text.find("\n", i)
            if nl == -1:
                return "", line
            line += 1
            i = nl + 1
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end == -1:
                return "", line
            line += text[i : end + 2].count("\n")
            i = end + 2
            continue
        break

    return text[i:].rstrip(), line


def split_statements(content: str) -> list[tuple[str, int, int]]:
    """Split SQL text into `(statement_sql, start_line, end_line)` tuples.

    Ignores semicolons inside string literals, quoted identifiers, and comments.
    """
    statements: list[tuple[str, int, int]] = []
    n = len(content)
    i = 0
    stmt_start_idx = 0
    stmt_start_line = 1
    cur_line = 1

    in_single = False
    in_double = False
    in_backtick = False
    in_line_comment = False
    in_block_comment = False

    while i < n:
        ch = content[i]
        nxt = content[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                cur_line += 1
            i += 1
            continue

        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            if ch == "\n":
                cur_line += 1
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
            elif ch == "\n":
                cur_line += 1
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
            elif ch == "\n":
                cur_line += 1
            i += 1
            continue

        if in_backtick:
            if ch == "`":
                in_backtick = False
            elif ch == "\n":
                cur_line += 1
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
            raw_chunk = content[stmt_start_idx:i]
            cleaned, code_start_line = _strip_leading_comments_and_ws(raw_chunk, stmt_start_line)
            if cleaned:
                end_line = code_start_line + cleaned.count("\n")
                statements.append((cleaned, code_start_line, end_line))
            stmt_start_idx = i + 1
            stmt_start_line = cur_line
            i += 1
            continue

        if ch == "\n":
            cur_line += 1
        i += 1

    if stmt_start_idx < n:
        raw_chunk = content[stmt_start_idx:]
        cleaned, code_start_line = _strip_leading_comments_and_ws(raw_chunk, stmt_start_line)
        if cleaned:
            end_line = code_start_line + cleaned.count("\n")
            statements.append((cleaned, code_start_line, end_line))

    return statements


def _dialect_candidates(sql: str, requested_dialect: str) -> list[str | None]:
    """Return ordered sqlglot dialect fallback list for a statement."""
    if requested_dialect != "auto":
        mapping = {
            "paimon": ["spark", "hive", "doris", None],
            "flink": ["spark", "hive", "doris", None],
            "doris": ["doris", "starrocks", "mysql", None],
            "starrocks": ["starrocks", "doris", "mysql", None],
            "spark": ["spark", "hive", None],
        }
        return mapping.get(requested_dialect.lower(), [requested_dialect, None])

    if _PAIMON_FLINK_HINT.search(sql):
        return ["spark", "hive", "doris", None]
    if _DORIS_SR_HINT.search(sql):
        return ["doris", "starrocks", "mysql", None]
    return ["doris", "starrocks", "spark", "hive", None]


def _parse_with_dialects(
    text: str,
    candidates: list[str | None],
) -> tuple[exp.Expression | None, str, str | None]:
    """Try each dialect on `text`; return `(expression, dialect, last_error)`.

    sqlglot may raise non-`ParseError` exceptions on pathological input (e.g. `RecursionError` on
    deeply nested expressions); every failure is treated as a parse error instead of aborting the audit.
    """
    fallback_expr: exp.Expression | None = None
    fallback_dialect = candidates[0] or "generic"
    last_error: str | None = None

    for cand in candidates:
        try:
            expr = sqlglot.parse_one(text, read=cand)
        except Exception as exc:  # noqa: BLE001 - third-party parser failures must never crash the audit
            last_error = f"{type(exc).__name__}: {exc}"
            continue
        if not isinstance(expr, exp.Command):
            return expr, cand or "generic", None
        if fallback_expr is None:
            fallback_expr = expr
            fallback_dialect = cand or "generic"

    return fallback_expr, fallback_dialect, last_error


def parse_statement(
    sql: str,
    file_path: str = "<memory>",
    start_line: int = 1,
    end_line: int | None = None,
    dialect: str = "auto",
) -> ParsedStatement:
    """Parse a single SQL statement with dialect fallback.

    Strips non-hint SQL comments before parsing and falls back to a second pass over
    `normalize_engine_syntax` output when plain text cannot be parsed into an AST.
    """
    if end_line is None:
        end_line = start_line + sql.count("\n")

    sanitized_sql, tmpl_hits = preprocess_sql_templates(sql)
    sanitized_sql = strip_non_hint_comments(sanitized_sql)
    candidates = _dialect_candidates(sanitized_sql, dialect)
    expr, used_dialect, last_error = _parse_with_dialects(sanitized_sql, candidates)

    used_syntax_normalization = False
    needs_rescue = expr is None or isinstance(expr, exp.Command)
    if needs_rescue:
        normalized_sql = normalize_engine_syntax(sanitized_sql)
        if normalized_sql != sanitized_sql:
            n_expr, n_dialect, n_error = _parse_with_dialects(
                normalized_sql, _dialect_candidates(normalized_sql, dialect)
            )
            if n_expr is not None and not isinstance(n_expr, exp.Command):
                expr, used_dialect = n_expr, n_dialect
                used_syntax_normalization = True
            elif expr is None and n_error:
                last_error = n_error

    return ParsedStatement(
        sql=sql,
        expression=expr,
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        dialect=used_dialect,
        parse_error=last_error if expr is None else None,
        used_template_preprocessing=bool(tmpl_hits),
        used_syntax_normalization=used_syntax_normalization,
    )


def parse_sql_text(
    content: str,
    file_path: str = "<memory>",
    dialect: str = "auto",
) -> list[ParsedStatement]:
    """Parse raw SQL text into a list of `ParsedStatement` objects."""
    supp = parse_suppressions(content)
    parsed: list[ParsedStatement] = []
    for stmt_sql, start_line, end_line in split_statements(content):
        stmt = parse_statement(
            stmt_sql,
            file_path=file_path,
            start_line=start_line,
            end_line=end_line,
            dialect=dialect,
        )
        stmt.suppressions = supp
        parsed.append(stmt)
    return parsed


def _read_sql_text(path: Path) -> str:
    """Decode a SQL file as UTF-8 (with or without BOM), then GB18030 (GBK/GB2312 superset) and latin-1.

    Legacy Chinese warehouse repositories commonly contain GBK-encoded SQL files; decoding must never
    abort an audit run.
    """
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def parse_sql_files(
    target: str | Path,
    dialect: str = "auto",
    base_dir: Path | None = None,
    exclude_patterns: list[str] | None = None,
) -> list[ParsedStatement]:
    """Discover and parse all `.sql` files under `target`."""
    target_path = Path(target)
    root = base_dir or (target_path.parent if target_path.is_file() else target_path)
    results: list[ParsedStatement] = []

    for file_path in discover_sql_files(target_path, exclude_patterns=exclude_patterns):
        try:
            rel_path = file_path.relative_to(root).as_posix()
        except ValueError:
            rel_path = file_path.as_posix()
        content = _read_sql_text(file_path)
        results.extend(parse_sql_text(content, file_path=rel_path, dialect=dialect))

    return results


def find_line_in_statement(
    stmt: ParsedStatement,
    pattern: str | re.Pattern[str],
    min_line: int | None = None,
) -> int:
    """Locate the 1-based line number of `pattern` inside a statement."""
    lines = stmt.sql.splitlines()
    start_idx = max(0, (min_line - stmt.start_line) if min_line is not None else 0)
    if isinstance(pattern, str):
        needle = pattern.lower()
        for idx in range(start_idx, len(lines)):
            if needle in lines[idx].lower():
                return stmt.start_line + idx
    else:
        for idx in range(start_idx, len(lines)):
            if pattern.search(lines[idx]):
                return stmt.start_line + idx
    return stmt.start_line
