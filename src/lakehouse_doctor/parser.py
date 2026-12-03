"""SQL file discovery, statement splitting with exact line tracking, and sqlglot parsing."""

from __future__ import annotations

import fnmatch
import logging
import os
import pickle
import re
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any

import sqlglot
from sqlglot import exp

from .cache import get_cached_file_statements, put_cached_file_statements
from .models import ParsedStatement, normalize_type_family
from .sql_scanner import (
    extract_balanced_parens_checked,
    iter_sql_segments,
    split_sql_statements,
)
from .suppressions import parse_suppressions, strip_non_hint_comments
from .template_preprocessor import (
    expand_jinja_branches,
    normalize_engine_syntax,
    preprocess_sql_templates_detailed,
)

logging.getLogger("sqlglot").setLevel(logging.ERROR)

_PAIMON_FLINK_HINT = re.compile(
    r"('connector'\s*=|NOT\s+ENFORCED|WATERMARK\s+FOR|PARTITIONED\s+BY)",
    re.IGNORECASE,
)
_DORIS_SR_HINT = re.compile(
    r"\b(DUPLICATE\s+KEY|UNIQUE\s+KEY|AGGREGATE\s+KEY|DISTRIBUTED\s+BY|BUCKETS)\b",
    re.IGNORECASE,
)
_TMPL_TOKEN_RE = re.compile(
    r"\$\{[^}]+\}|\$\[[^\]]+\]|\#\{[^}]+\}|\{\{.*?\}\}|\{%.*?%\}|\$[A-Za-z_]\w*"
)
_USE_CATALOG_RE = re.compile(
    r"^\s*(?:(?:USE|SET)\s+CATALOG|SWITCH)\s+[`\"']?([A-Za-z_]\w*)[`\"']?\s*;?\s*$",
    re.IGNORECASE,
)
_USE_DB_RE = re.compile(
    r"^\s*USE\s+(?:DATABASE\s+|SCHEMA\s+)?[`\"']?([A-Za-z_]\w*)[`\"']?"
    r"(?:\s*\.\s*[`\"']?([A-Za-z_]\w*)[`\"']?)?\s*;?\s*$",
    re.IGNORECASE,
)
_TABLE_DDL_HEADER_RE = re.compile(
    r"^\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?|REPLACE\s+)(?:EXTERNAL\s+|TEMPORARY\s+)?TABLE\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?([`\w.$]+)",
    re.IGNORECASE | re.DOTALL,
)
_DDL_AGG_RE = re.compile(
    r"(?<=[\w)>])\s+(REPLACE_IF_NOT_NULL|REPLACE|SUM|MIN|MAX|BITMAP_UNION|HLL_UNION|QUANTILE_UNION)\b"
    r"(?=\s*(?:,|$|NOT\b|NULL\b|DEFAULT\b|COMMENT\b))",
    re.IGNORECASE,
)
_DDL_AGG_KEY_RE = re.compile(r"\bAGGREGATE(?=\s+KEY\s*\()", re.IGNORECASE)
_DDL_PARTITION_RE = re.compile(r"\b(AUTO\s+)?PARTITION\s+BY\s+(RANGE|LIST)\s*(?=\()", re.IGNORECASE)
_DDL_PARTITION_VALUES_RE = re.compile(
    r"\bVALUES\s+(LESS\s+THAN\s+)?(?=\[|\(|MAXVALUE\b)", re.IGNORECASE
)
_DDL_PROPERTY_PAIR = r"""(?:'[^']*'|"[^"]*")\s*=\s*(?:'[^']*'|"[^"]*")"""
_DDL_PARTITION_PROPERTIES_RE = re.compile(
    rf"\s*\(\s*{_DDL_PROPERTY_PAIR}(?:\s*,\s*{_DDL_PROPERTY_PAIR})*\s*\)"
)
_DDL_RANGE_START_RE = re.compile(r"\[\s*(?=\()")
_DDL_MAXVALUE_RE = re.compile(r"MAXVALUE\b", re.IGNORECASE)
_ENGINE_COLUMN_TYPES = {
    "AGG_STATE",
    "BINARY",
    "IPV4",
    "IPV6",
    "OBJECT",
    "PERCENTILE",
    "QUANTILE_STATE",
    "VARBINARY",
}
_DDL_FILE_HINT_RE = re.compile(r"\b(?:CREATE|REPLACE|ALTER)\b", re.IGNORECASE)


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


def split_statements(content: str) -> list[tuple[str, int, int]]:
    """Split SQL text into `(statement_sql, start_line, end_line)` tuples.

    Ignores semicolons inside string literals, quoted identifiers, and comments.
    """
    return split_sql_statements(content)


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


def _normalize_table_ddl(sql: str, column_start: int) -> str:
    """Translate Doris DDL extensions into syntax sqlglot can validate."""
    _, column_end, closed = extract_balanced_parens_checked(sql, column_start)
    if not closed:
        return sql
    code = "".join(
        sql[start:end] if kind == "code" else re.sub(r"[^\n]", " ", sql[start:end])
        for kind, start, end in iter_sql_segments(sql)
    )
    edits = [
        (m.start(1), m.end(1), " " * len(m[1]))
        for m in _DDL_AGG_RE.finditer(code, column_start + 1, column_end)
    ]
    # Older sqlglot versions support DUPLICATE KEY but cannot parse the equivalent key list syntax
    # on an AGGREGATE KEY table. Catalog metadata always comes from the original SQL.
    edits.extend(
        (m.start(), m.end(), "DUPLICATE") for m in _DDL_AGG_KEY_RE.finditer(code, column_end + 1)
    )
    for part in _DDL_PARTITION_RE.finditer(code, column_end + 1):
        _, key_end, closed = extract_balanced_parens_checked(sql, part.end())
        if not closed:
            continue
        part_open = re.match(r"\s*\(", code[key_end + 1 :])
        if part_open is None:
            continue
        start = key_end + part_open.end()
        if empty := re.match(r"\s*\)", code[start + 1 :]):
            end = start + 1 + empty.end()
            if part[1]:
                edits.append((part.start(1), part.end(1), re.sub(r"[^\n]", " ", part[1])))
            edits.append((part.start(2), part.end(2), " " * len(part[2])))
            edits.append((start, end, re.sub(r"[^\n]", " ", sql[start:end])))
            continue
        _, end, closed = extract_balanced_parens_checked(sql, start)
        if not closed:
            continue
        for values in _DDL_PARTITION_VALUES_RE.finditer(code, start + 1, end):
            bound_start = values.end()
            if maxvalue := _DDL_MAXVALUE_RE.match(code, bound_start):
                edits.append((bound_start, maxvalue.end(), "(MAXVALUE)"))
            elif range_start := _DDL_RANGE_START_RE.match(code, bound_start):
                _, lower_end, lower_closed = extract_balanced_parens_checked(sql, range_start.end())
                upper = re.match(r"\s*,\s*\(", code[lower_end + 1 :]) if lower_closed else None
                if upper is not None:
                    _, upper_end, upper_closed = extract_balanced_parens_checked(
                        sql, lower_end + upper.end()
                    )
                    close = re.match(r"\s*[\])]", code[upper_end + 1 :]) if upper_closed else None
                    if close is not None:
                        # sqlglot accepts only LESS THAN bounds. Parse both bounds as ordinary
                        # partition values, so malformed expressions in either still fail.
                        edits.append((bound_start, bound_start + 1, "LESS THAN ("))
                        edits.append((upper_end + close.end(), upper_end + close.end() + 1, ")"))
            elif values[1] and sql[bound_start] == "(":
                _, bound_end, bound_closed = extract_balanced_parens_checked(sql, bound_start)
                props = (
                    _DDL_PARTITION_PROPERTIES_RE.match(sql, bound_end + 1) if bound_closed else None
                )
                if props is not None:
                    edits.append((props.start(), props.end(), re.sub(r"[^\n]", " ", props[0])))

    for start, end, replacement in sorted(set(edits), reverse=True):
        sql = sql[:start] + replacement + sql[end:]
    return sql


def _table_schema_error(schema: exp.Schema, *, has_query: bool) -> str | None:
    for data_type in schema.find_all(exp.DataType):
        if data_type.this == exp.DataType.Type.USERDEFINED:
            type_sql = data_type.sql()
            base = type_sql.split("(", 1)[0].upper()
            if base not in _ENGINE_COLUMN_TYPES and normalize_type_family(type_sql) == "UNKNOWN":
                return f"Unsupported column type `{type_sql}`."
    if not has_query:
        for column in schema.expressions:
            if isinstance(column, exp.Identifier):
                return f"Missing column type for `{column.name}`."
    return None


def parse_statement(
    sql: str,
    file_path: str = "<memory>",
    start_line: int = 1,
    end_line: int | None = None,
    dialect: str = "auto",
    pre_sanitized: str | None = None,
    used_templates: bool | None = None,
    default_catalog: str | None = None,
    default_database: str | None = None,
    dropped_template_branch_lines: tuple[int, ...] = (),
) -> ParsedStatement:
    """Parse a single SQL statement with dialect fallback.

    Strips non-hint SQL comments before parsing and falls back to a second pass over
    `normalize_engine_syntax` output when plain text cannot be parsed into an AST.
    """
    if end_line is None:
        end_line = start_line + sql.count("\n")

    if pre_sanitized is not None:
        sanitized_sql = pre_sanitized
        branch_lines = dropped_template_branch_lines
        has_tmpl = (
            used_templates if used_templates is not None else bool(_TMPL_TOKEN_RE.search(sql))
        ) or bool(branch_lines)
    else:
        sanitized_sql, tmpl_hits, dropped = preprocess_sql_templates_detailed(
            sql, limit_placeholder="?"
        )
        branch_lines = tuple(start_line + ln - 1 for ln in dropped)
        has_tmpl = bool(tmpl_hits or branch_lines)

    stripped_sql = strip_non_hint_comments(sanitized_sql)
    stored_sanitized = sql if stripped_sql == sql else stripped_sql
    candidates = _dialect_candidates(stripped_sql, dialect)

    table_ddl = _TABLE_DDL_HEADER_RE.match(stripped_sql)
    ddl_check_sql = stripped_sql
    if (
        table_ddl
        and (open_paren := re.match(r"\s*\(", stripped_sql[table_ddl.end() :]))
        and (_DDL_PARTITION_RE.search(stripped_sql) or _DDL_AGG_KEY_RE.search(stripped_sql))
    ):
        ddl_check_sql = _normalize_table_ddl(stripped_sql, table_ddl.end() + open_paren.end() - 1)
    expr, used_dialect, last_error = _parse_with_dialects(ddl_check_sql, candidates)
    if ddl_check_sql != stripped_sql and not isinstance(expr, exp.Create):
        expr, used_dialect, last_error = _parse_with_dialects(stripped_sql, candidates)

    used_syntax_normalization = False
    if expr is None or isinstance(expr, exp.Command):
        normalized_sql = normalize_engine_syntax(stripped_sql)
        if normalized_sql != stripped_sql:
            n_expr, n_dialect, n_error = _parse_with_dialects(
                normalized_sql, _dialect_candidates(normalized_sql, dialect)
            )
            if n_expr is not None and not isinstance(n_expr, exp.Command):
                expr, used_dialect, last_error = n_expr, n_dialect, None
                used_syntax_normalization = True
            elif expr is None and n_error:
                last_error = n_error

    if table_ddl and isinstance(expr, exp.Create) and isinstance(expr.this, exp.Schema):
        last_error = _table_schema_error(expr.this, has_query=expr.expression is not None)
        if last_error or expr.expression is None:
            # The catalog extracts metadata from the original dialect-specific SQL.
            expr = None
    elif table_ddl and isinstance(expr, exp.Command):
        expr, last_error = None, last_error or "Malformed or unsupported CREATE TABLE syntax."

    return ParsedStatement(
        sql=sql,
        expression=expr,
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        dialect=used_dialect,
        parse_error=last_error if expr is None else None,
        used_template_preprocessing=has_tmpl,
        used_syntax_normalization=used_syntax_normalization,
        sanitized_sql=stored_sanitized,
        default_catalog=default_catalog,
        default_database=default_database,
        dropped_template_branch_lines=branch_lines,
    )


def _parse_variant_statements(
    variant_content: str,
    orig_lines: list[str],
    file_path: str,
    dialect: str,
    supp: Any,
    indeterminate_lines: list[int],
    is_branch_variant: bool,
    force_templated: bool,
    seen_spans: set[tuple[str, int, int, str | None, str | None]],
) -> list[ParsedStatement]:
    sanitized_content, _, pre_dropped = preprocess_sql_templates_detailed(
        variant_content,
        limit_placeholder="?",
    )
    all_indet = sorted(set(indeterminate_lines) | set(pre_dropped))
    san_spans = split_statements(sanitized_content)
    if all_indet and not san_spans:
        return [
            ParsedStatement(
                sql="",
                expression=None,
                file_path=file_path,
                start_line=all_indet[0],
                end_line=all_indet[-1],
                dialect=dialect,
                used_template_preprocessing=True,
                dropped_template_branch_lines=tuple(all_indet),
            )
        ]

    line_touch_counts: dict[int, int] = {}
    for _, s_line, e_line in san_spans:
        line_touch_counts[s_line] = line_touch_counts.get(s_line, 0) + 1
        if e_line != s_line:
            line_touch_counts[e_line] = line_touch_counts.get(e_line, 0) + 1

    span_indet: list[list[int]] = [[] for _ in san_spans]
    for ln in all_indet:
        target_idx = -1
        for idx, (_, s_line, e_line) in enumerate(san_spans):
            if s_line <= ln <= e_line:
                target_idx = idx
                break
        if target_idx == -1 and san_spans:
            preceding = [idx for idx, (_, s_line, _) in enumerate(san_spans) if s_line <= ln]
            target_idx = preceding[-1] if preceding else 0
        if target_idx != -1:
            span_indet[target_idx].append(ln)

    parsed: list[ParsedStatement] = []
    cur_catalog: str | None = None
    cur_database: str | None = None

    for idx, (san_sql, start_line, end_line) in enumerate(san_spans):
        clean_single = strip_non_hint_comments(san_sql).strip()
        m_cat = _USE_CATALOG_RE.match(clean_single)
        if m_cat:
            cur_catalog = m_cat.group(1)
            cur_database = None
        else:
            m_db = _USE_DB_RE.match(clean_single)
            if m_db:
                if m_db.group(2):
                    cur_catalog = m_db.group(1)
                    cur_database = m_db.group(2)
                else:
                    cur_database = m_db.group(1)

        span_key = (san_sql.strip(), start_line, end_line, cur_catalog, cur_database)
        if span_key in seen_spans:
            continue
        seen_spans.add(span_key)

        if (
            not is_branch_variant
            and orig_lines
            and 1 <= start_line <= end_line <= len(orig_lines)
            and line_touch_counts.get(start_line, 0) == 1
            and line_touch_counts.get(end_line, 0) == 1
        ):
            raw_sql = "\n".join(orig_lines[start_line - 1 : end_line]).strip() or san_sql
            if raw_sql.endswith(";") and not san_sql.rstrip().endswith(";"):
                raw_sql = raw_sql[:-1].rstrip()
        else:
            raw_sql = san_sql

        stmt_dropped = tuple(span_indet[idx])
        stmt = parse_statement(
            raw_sql,
            file_path=file_path,
            start_line=start_line,
            end_line=end_line,
            dialect=dialect,
            pre_sanitized=san_sql,
            used_templates=force_templated
            or bool(_TMPL_TOKEN_RE.search(raw_sql))
            or bool(stmt_dropped),
            default_catalog=cur_catalog,
            default_database=cur_database,
            dropped_template_branch_lines=stmt_dropped,
        )
        stmt.is_branch_variant = is_branch_variant
        stmt.suppressions = supp
        parsed.append(stmt)
    return parsed


def parse_sql_text(
    content: str,
    file_path: str = "<memory>",
    dialect: str = "auto",
) -> list[ParsedStatement]:
    """Parse raw SQL text into `ParsedStatement` objects (expanding Jinja conditional branches)."""
    supp = parse_suppressions(content)
    raw_variants, indet_lines = expand_jinja_branches(content)
    orig_lines = content.splitlines()
    force_tmpl = len(raw_variants) > 1 or bool(indet_lines)
    seen_spans: set[tuple[str, int, int, str | None, str | None]] = set()

    parsed = _parse_variant_statements(
        raw_variants[0],
        orig_lines,
        file_path,
        dialect,
        supp,
        indet_lines,
        is_branch_variant=False,
        force_templated=force_tmpl,
        seen_spans=seen_spans,
    )
    for var_content in raw_variants[1:]:
        parsed.extend(
            _parse_variant_statements(
                var_content,
                orig_lines,
                file_path,
                dialect,
                supp,
                [],
                is_branch_variant=True,
                force_templated=True,
                seen_spans=seen_spans,
            )
        )
    return parsed


def _read_sql_text(path: Path) -> str:
    """Decode a SQL file as UTF-8 (with or without BOM), then GB18030 (GBK/GB2302 superset) and latin-1.

    Legacy Chinese warehouse repositories commonly contain GBK-encoded SQL files; decoding must never
    abort an audit run.
    """
    return _decode_sql_text(path.read_bytes())


def _decode_sql_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _parse_file_batch_worker(
    batch: list[tuple[int, str, str]],
    dialect: str,
) -> list[tuple[int, list[ParsedStatement]]]:
    """Worker helper executed in a subprocess to parse a batch of uncached SQL files."""
    out: list[tuple[int, list[ParsedStatement]]] = []
    for idx, file_path_str, rel_path in batch:
        content = _read_sql_text(Path(file_path_str))
        stmts = parse_sql_text(content, file_path=rel_path, dialect=dialect)
        out.append((idx, stmts))
    return out


def parse_sql_files(
    target: str | Path,
    dialect: str = "auto",
    base_dir: Path | None = None,
    exclude_patterns: list[str] | None = None,
    use_cache: bool = True,
    jobs: int | None = None,
    ddl_only_except: set[str] | None = None,
) -> list[ParsedStatement]:
    """Discover and parse `.sql` files under `target` (optionally skipping non-DDL outside `ddl_only_except`)."""
    target_path = Path(target)
    root = base_dir or (target_path.parent if target_path.is_file() else target_path)
    discovered = discover_sql_files(target_path, exclude_patterns=exclude_patterns)

    slot_results: list[list[ParsedStatement] | None] = [None] * len(discovered)
    uncached: list[tuple[int, Path, str]] = []

    for idx, file_path in enumerate(discovered):
        try:
            rel_path = file_path.relative_to(root).as_posix()
        except ValueError:
            rel_path = file_path.as_posix()

        cached = get_cached_file_statements(file_path, rel_path, dialect) if use_cache else None
        if cached is not None:
            slot_results[idx] = cached
        elif ddl_only_except is not None and rel_path not in ddl_only_except:
            content = _read_sql_text(file_path)
            if _DDL_FILE_HINT_RE.search(content):
                uncached.append((idx, file_path, rel_path))
            else:
                slot_results[idx] = []
        else:
            uncached.append((idx, file_path, rel_path))

    worker_count = max(1, jobs) if jobs is not None else min(os.cpu_count() or 4, 8)
    if worker_count > 1 and len(uncached) >= 32:
        num_batches = min(len(uncached), worker_count * 4)
        batches: list[list[tuple[int, str, str]]] = [
            [(idx, str(fp), rel) for idx, fp, rel in uncached[i::num_batches]]
            for i in range(num_batches)
        ]
        try:
            with ProcessPoolExecutor(max_workers=worker_count) as pool:
                for batch_out in pool.map(
                    _parse_file_batch_worker,
                    batches,
                    [dialect] * len(batches),
                ):
                    for idx, stmts in batch_out:
                        slot_results[idx] = stmts
        except (OSError, RuntimeError, pickle.PickleError):
            pass

    for idx, file_path, rel_path in uncached:
        file_stmts = slot_results[idx]
        if file_stmts is None:
            content = _read_sql_text(file_path)
            file_stmts = parse_sql_text(content, file_path=rel_path, dialect=dialect)
            slot_results[idx] = file_stmts
        if use_cache:
            put_cached_file_statements(file_path, rel_path, dialect, file_stmts)

    results: list[ParsedStatement] = []
    for file_stmts in slot_results:
        if file_stmts:
            results.extend(file_stmts)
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
