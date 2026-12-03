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
from .models import ParsedStatement
from .sql_scanner import (
    blank_sql_comments,
    extract_balanced_parens_checked,
    has_balanced_parens,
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
_TMPL_TOKEN_RE = re.compile(r"\$\{[^}]+\}|\#\{[^}]+\}|\{\{.*?\}\}|\{%.*?%\}|\$[A-Za-z_]\w*")
_USE_CATALOG_RE = re.compile(
    r"^\s*USE\s+CATALOG\s+[`\"']?([A-Za-z_]\w*)[`\"']?\s*;?\s*$",
    re.IGNORECASE,
)
_USE_DB_RE = re.compile(
    r"^\s*USE\s+(?:DATABASE\s+|SCHEMA\s+)?[`\"']?([A-Za-z_]\w*)[`\"']?"
    r"(?:\s*\.\s*[`\"']?([A-Za-z_]\w*)[`\"']?)?\s*;?\s*$",
    re.IGNORECASE,
)
_FAST_DDL_HEADER_RE = re.compile(
    r"^\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?|REPLACE\s+)(?:EXTERNAL\s+|TEMPORARY\s+)?TABLE\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?([`\w.$]+)",
    re.IGNORECASE | re.DOTALL,
)
_CTAS_KW_RE = re.compile(r"\bAS\s+(?:SELECT|WITH)\b", re.IGNORECASE)
_LIKE_DDL_RE = re.compile(r"^\s*LIKE\b", re.IGNORECASE)
_HAS_COL_DEF_RE = re.compile(r"[`\"']?[A-Za-z_]\w*[`\"']?\s+[A-Za-z_]")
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


def _can_fast_parse_ddl(sql: str) -> bool:
    """True for structurally complete plain CREATE TABLE DDLs that regex catalog parser handles without AST."""
    clean = blank_sql_comments(sql)
    m = _FAST_DDL_HEADER_RE.match(clean)
    if not m:
        return False
    after = clean[m.end() :]
    if _CTAS_KW_RE.search(after):
        return False
    open_idx = clean.find("(", m.end())
    if open_idx == -1:
        return False
    between = clean[m.end() : open_idx].strip()
    if between and _LIKE_DDL_RE.match(between):
        return False
    if between:
        return False
    if not has_balanced_parens(clean):
        return False
    body, _, closed_ok = extract_balanced_parens_checked(clean, open_idx)
    return closed_ok and bool(_HAS_COL_DEF_RE.search(body))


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
            (used_templates if used_templates is not None else bool(_TMPL_TOKEN_RE.search(sql)))
            or bool(branch_lines)
        )
    else:
        sanitized_sql, tmpl_hits, dropped = preprocess_sql_templates_detailed(sql)
        branch_lines = tuple(start_line + ln - 1 for ln in dropped)
        has_tmpl = bool(tmpl_hits or branch_lines)

    stripped_sql = strip_non_hint_comments(sanitized_sql)
    stored_sanitized = sql if stripped_sql == sql else stripped_sql
    candidates = _dialect_candidates(stripped_sql, dialect)

    if _can_fast_parse_ddl(stripped_sql):
        used_dialect = (candidates[0] or "generic") if candidates else "generic"
        return ParsedStatement(
            sql=sql,
            expression=None,
            file_path=file_path,
            start_line=start_line,
            end_line=end_line,
            dialect=used_dialect,
            parse_error=None,
            used_template_preprocessing=has_tmpl,
            used_syntax_normalization=False,
            sanitized_sql=stored_sanitized,
            default_catalog=default_catalog,
            default_database=default_database,
            dropped_template_branch_lines=branch_lines,
        )

    expr, used_dialect, last_error = _parse_with_dialects(stripped_sql, candidates)

    used_syntax_normalization = False
    needs_rescue = expr is None or isinstance(expr, exp.Command)
    if needs_rescue:
        normalized_sql = normalize_engine_syntax(stripped_sql)
        if normalized_sql != stripped_sql:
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
    seen_spans: set[tuple[str, int, int]],
) -> list[ParsedStatement]:
    sanitized_content, _, pre_dropped = preprocess_sql_templates_detailed(variant_content)
    all_indet = sorted(set(indeterminate_lines) | set(pre_dropped))
    san_spans = split_statements(sanitized_content)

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

        span_key = (san_sql.strip(), start_line, end_line)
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
            used_templates=force_templated or bool(_TMPL_TOKEN_RE.search(raw_sql)) or bool(stmt_dropped),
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
    seen_spans: set[tuple[str, int, int]] = set()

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
    data = path.read_bytes()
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
