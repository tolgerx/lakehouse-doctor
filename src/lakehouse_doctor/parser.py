"""SQL file discovery, statement splitting with exact line tracking, and sqlglot parsing."""

from __future__ import annotations

import fnmatch
import logging
import os
import pickle
import re
import sys
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path, PurePosixPath
from stat import S_ISREG
from threading import local
from typing import Any

from sqlglot import Dialect, exp
from sqlglot.errors import ParseError
from sqlglot.parser import Parser
from sqlglot.tokens import Tokenizer

from ._file_text import _decode_sql_text
from .cache import (
    get_cached_file_statements,
    load_parse_cache_bundle,
    parse_cache_enabled,
    put_cached_file_statements,
    save_parse_cache_bundle,
)
from .models import ParsedStatement, normalize_type_family
from .sql_scanner import (
    TABLE_DDL_HEADER_RE,
    blank_non_newlines,
    extract_balanced_parens_checked,
    has_unquoted_semicolon,
    iter_sql_segments,
    split_sql_statements,
)
from .suppressions import parse_suppressions, strip_non_hint_comments
from .template_preprocessor import (
    expand_jinja_branches,
    is_template_value,
    normalize_engine_syntax,
    preprocess_sql_templates_detailed,
)

logging.getLogger("sqlglot").setLevel(logging.ERROR)

_PAIMON_FLINK_HINT = re.compile(
    r"('connector'\s*=|NOT\s+ENFORCED|WATERMARK\s+FOR|PARTITIONED\s+BY)", re.IGNORECASE,
)
_DORIS_SR_HINT = re.compile(
    r"\b(DUPLICATE\s+KEY|UNIQUE\s+KEY|AGGREGATE\s+KEY|DISTRIBUTED\s+BY|BUCKETS)\b", re.IGNORECASE,
)
_TMPL_TOKEN_RE = re.compile(
    r"\$\{[^}]+\}|\$\[[^\]]+\]|\#\{[^}]+\}|\{\{.*?\}\}|\{%.*?%\}|\$[A-Za-z_]\w*"
)
_USE_IDENT = r"""(`(?:``|[^`])+`|"(?:""|[^"])+"|'(?:''|[^'])+'|[A-Za-z_]\w*)"""
_USE_CATALOG_RE = re.compile(
    rf"^\s*(?:(?:USE|SET)\s+CATALOG|SWITCH)\s+{_USE_IDENT}\s*;?\s*$", re.IGNORECASE
)
_USE_DB_RE = re.compile(
    rf"^\s*USE\s+(?:DATABASE\s+|SCHEMA\s+)?{_USE_IDENT}(?:\s*\.\s*{_USE_IDENT})?\s*;?\s*$",
    re.IGNORECASE,
)
_SET_RE = re.compile(r"^\s*SET\s+\S", re.IGNORECASE)
_DDL_AGG_RE = re.compile(
    r"(?<=[\w)>])\s+(REPLACE_IF_NOT_NULL|REPLACE|SUM|MIN|MAX|BITMAP_UNION|HLL_UNION|"
    r"QUANTILE_UNION|PERCENTILE_UNION|GENERIC)\b"
    r"(?=\s*(?:[,)]|$|NOT\b|NULL\b|DEFAULT\b|COMMENT\b))",
    re.IGNORECASE,
)
_DDL_AGG_KEY_RE = re.compile(r"\bAGGREGATE(?=\s+KEY\s*\()", re.IGNORECASE)
_DDL_PRIMARY_KEY_RE = re.compile(r"\bPRIMARY(?=\s+KEY\s*\()", re.IGNORECASE)
_DDL_PARTITION_RE = re.compile(r"\b(AUTO\s+)?PARTITION\s+BY\s+(RANGE|LIST)\s*(?=\()", re.IGNORECASE)
_DDL_DELIMITER_RE = re.compile(
    r"\b(?:ARRAY|MAP|STRUCT|ROW|MULTISET|LIST|AGG_STATE)\s*<|[(),>]", re.IGNORECASE,
)
_DDL_IDENT = r'''(?:`(?:``|[^`])+`|"(?:""|[^"])+"|[A-Za-z_$][\w$]*)'''
_DDL_TYPE_RE = re.compile(
    rf"\s*{_DDL_IDENT}\s+(BITMAP|PERCENTILE|QUANTILE_STATE|HLL|AGG_STATE)\b", re.IGNORECASE,
)
_DDL_TYPE_ANGLE_RE = re.compile(r"\s*<")
_DDL_ANGLE_RE = re.compile(r"[<>]")
_DDL_WATERMARK_RE = re.compile(rf"\s*WATERMARK\s+FOR\s+{_DDL_IDENT}\s+AS\s+\S", re.IGNORECASE)
_DDL_COLUMN_EXTENSION_RE = re.compile(
    r"\b(?:BITMAP|PERCENTILE|QUANTILE_STATE|HLL|AGG_STATE|WATERMARK)\b", re.IGNORECASE,
)
_DROP_PARTITION_ACTION = rf"DROP\s+PARTITION\s+(?:(IF\s+EXISTS)\s+)?((?!IF\b){_DDL_IDENT})"
_DROP_PARTITION_ACTION_RE = re.compile(_DROP_PARTITION_ACTION, re.IGNORECASE)
_ALTER_TABLE_PREFIX = (
    rf"\s*ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?{_DDL_IDENT}(?:\s*\.\s*{_DDL_IDENT}){{0,2}}\s+"
)
_DROP_PARTITION_HEAD_RE = re.compile(rf"{_ALTER_TABLE_PREFIX}DROP\s+PARTITION\b", re.IGNORECASE)
_PAREN_DROP_PARTITION_RE = re.compile(r"\s*(?:IF\s+EXISTS\s*)?\(", re.IGNORECASE)
_BARE_DROP_PARTITIONS_RE = re.compile(
    rf"{_ALTER_TABLE_PREFIX}(?P<actions>{_DROP_PARTITION_ACTION}(?:\s*,\s*{_DROP_PARTITION_ACTION})*)\s*;?\s*",
    re.IGNORECASE,
)
_DDL_PARTITION_VALUES_RE = re.compile(
    r"\s*PARTITION\s+(?:[\w$]+\s+)?VALUES\s+(?:(?:LESS\s+THAN|IN)\s+)?(?=\[|\(|MAXVALUE\b)",
    re.IGNORECASE,
)
_DDL_PROPERTY_STRING = r"""(?:'(?:\\.|''|[^'\\])*'|"(?:\\.|""|[^"\\])*")"""
_DDL_PROPERTY_PAIR = rf"{_DDL_PROPERTY_STRING}\s*=\s*{_DDL_PROPERTY_STRING}"
_DDL_PARTITION_PROPERTIES_RE = re.compile(
    rf"\s*\(\s*{_DDL_PROPERTY_PAIR}(?:\s*,\s*{_DDL_PROPERTY_PAIR})*\s*\)"
)
_DDL_RANGE_START_RE = re.compile(r"\[\s*(?=\()")
_DDL_MAXVALUE_RE = re.compile(r"MAXVALUE\b", re.IGNORECASE)
_OPEN_PAREN_RE = re.compile(r"\s*\(")
_CLOSE_PAREN_RE = re.compile(r"\s*\)")
_DDL_RANGE_UPPER_RE = re.compile(r"\s*,\s*\(")
_DDL_RANGE_END_RE = re.compile(r"\s*[\])]")
_DDL_NEXT_PARTITION_RE = re.compile(r"\s*,")
_ENGINE_COLUMN_TYPES = {
    "AGG_STATE", "BINARY", "BITMAP", "HLL", "IPV4", "IPV6", "OBJECT", "PERCENTILE",
    "QUANTILE_STATE", "VARBINARY",
}
_DDL_FILE_HINT_RE = re.compile(
    r"\b(?:CREATE|ALTER)\b|\bREPLACE\s+(?:EXTERNAL\s+|TEMPORARY\s+)?TABLE\b", re.IGNORECASE
)
_EXCLUDED_DIRS = {".git", ".venv", "node_modules"}
_SQLGLOT_STATE = local()
_FileTask = tuple[int, Path, str, str | None, tuple[int, int] | None]


def _is_excluded(rel_posix: str, exclude_patterns: list[str] | None) -> bool:
    if not exclude_patterns:
        return False
    posix_path = PurePosixPath(rel_posix)
    for pat in exclude_patterns:
        cleaned = pat.strip().removeprefix("./")
        if not cleaned:
            continue
        if fnmatch.fnmatch(rel_posix, cleaned) or posix_path.match(cleaned):
            return True
    return False


def discover_sql_files(
    target: str | Path, exclude_patterns: list[str] | None = None,
) -> list[Path]:
    """Discover `.sql` files from a file or directory path in deterministic order."""
    return [path for path, _ in _discover_sql_entries(target, exclude_patterns)]


def _target_stat(target: str | Path) -> os.stat_result:
    try:
        return Path(target).stat()
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Path not found: {target}") from exc


def _discover_sql_entries(
    target: str | Path, exclude_patterns: list[str] | None, *, target_stat: os.stat_result | None = None,
) -> list[tuple[Path, tuple[int, int]]]:
    path = Path(target)
    st = target_stat if target_stat is not None else _target_stat(target)
    if S_ISREG(st.st_mode):
        return [(path, (st.st_mtime_ns, st.st_size))]
    files: list[tuple[Path, tuple[int, int]]] = []
    directories = [(path, "")]
    while directories:
        directory, prefix = directories.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    rel = prefix + entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if (
                            os.path.normcase(entry.name) not in _EXCLUDED_DIRS
                            and not _is_excluded(rel, exclude_patterns)
                            and not _is_excluded(rel + "/", exclude_patterns)
                        ):
                            directories.append((Path(entry.path), rel + "/"))
                    elif entry.name.lower().endswith(".sql") and not _is_excluded(rel, exclude_patterns):
                        try:
                            st = entry.stat()
                        except (FileNotFoundError, PermissionError):
                            continue
                        if S_ISREG(st.st_mode):
                            files.append((Path(entry.path), (st.st_mtime_ns, st.st_size)))
        except (FileNotFoundError, PermissionError):
            continue
    return sorted(files, key=lambda item: item[0])


def split_statements(content: str) -> list[tuple[str, int, int]]:
    """Split SQL text into `(statement_sql, start_line, end_line)` tuples.

    Ignores semicolons inside string literals, quoted identifiers, and comments.
    """
    return split_sql_statements(content)


def _dialect_candidates(sql: str, requested_dialect: str) -> list[str | None]:
    """Return ordered sqlglot dialect fallback list for a statement."""
    if requested_dialect != "auto":
        mapping = {
            "paimon": ["spark", "hive", "doris", None], "flink": ["spark", "hive", "doris", None],
            "doris": ["doris", "starrocks", "mysql", None],
            "starrocks": ["starrocks", "doris", "mysql", None], "spark": ["spark", "hive", None],
        }
        return mapping.get(requested_dialect.lower(), [requested_dialect, None])

    if _PAIMON_FLINK_HINT.search(sql):
        return ["spark", "hive", "doris", None]
    if _DORIS_SR_HINT.search(sql):
        return ["doris", "starrocks", "mysql", None]
    return ["doris", "starrocks", "spark", "hive", None]


def _use_identifier(token: str) -> exp.Identifier:
    quote = token[0]
    if quote in "`\"'":
        return exp.to_identifier(token[1:-1].replace(quote * 2, quote), quoted=True)
    return exp.to_identifier(token, quoted=False)


def _sqlglot_parser(candidate: str | None) -> tuple[Tokenizer, Parser]:
    # Tokenizers and parsers keep mutable state. `parse` resets its state on each call,
    # and a thread-local cache keeps concurrent callers from sharing those instances.
    parsers = getattr(_SQLGLOT_STATE, "parsers", None)
    if parsers is None:
        parsers = _SQLGLOT_STATE.parsers = {}
    if candidate not in parsers:
        dialect = Dialect.get_or_raise(candidate)
        parsers[candidate] = (dialect.tokenizer(), dialect.parser())
    return parsers[candidate]


def _parse_with_dialects(
    text: str, candidates: list[str | None],
) -> tuple[exp.Expression | None, str, str | None]:
    """Try each dialect on `text`; return `(expression, dialect, last_error)`.

    sqlglot may raise non-`ParseError` exceptions on pathological input (e.g. `RecursionError` on
    deeply nested expressions); every failure is treated as a parse error instead of aborting the audit.
    """
    fallback_expr: exp.Expression | None = None
    fallback_dialect = candidates[0] or "generic"
    last_error: str | None = None

    if use_catalog := _USE_CATALOG_RE.match(text):
        if text.lstrip()[:3].upper() == "USE":
            table = exp.Table(this=_use_identifier(use_catalog[1]))
            return exp.Use(this=table, kind=exp.Var(this="CATALOG")), fallback_dialect, None
        return None, fallback_dialect, None
    if use_db := _USE_DB_RE.match(text):
        table = exp.Table(this=_use_identifier(use_db[2] or use_db[1]))
        if use_db[2]:
            table.set("db", _use_identifier(use_db[1]))
        return exp.Use(this=table), fallback_dialect, None
    if _SET_RE.match(text) and (
        ";" not in text or not has_unquoted_semicolon(text.rstrip().removesuffix(";"))
    ):
        return None, fallback_dialect, None

    for cand in candidates:
        try:
            tokenizer, parser = _sqlglot_parser(cand)
            parsed = parser.parse(tokenizer.tokenize(text), text)
            if not parsed or parsed[0] is None:
                raise ParseError(f"No expression was parsed from '{text}'")
            expr = exp.Block(expressions=parsed) if len(parsed) > 1 else parsed[0]
        except Exception as exc:  # noqa: BLE001 - third-party parser failures must never crash the audit
            last_error = f"{type(exc).__name__}: {exc}"
            continue
        if not isinstance(expr, exp.Command):
            return expr, cand or "generic", None
        if fallback_expr is None:
            fallback_expr = expr
            fallback_dialect = cand or "generic"

    return fallback_expr, fallback_dialect, last_error


def _ddl_item_spans(sql: str) -> Iterator[tuple[int, int]]:
    """Yield comma-separated DDL item spans, respecting quotes and nested types."""
    parens = angles = start = 0
    for kind, segment_start, segment_end in iter_sql_segments(sql):
        if kind != "code":
            continue
        for token in _DDL_DELIMITER_RE.finditer(sql, segment_start, segment_end):
            delimiter = sql[token.end() - 1]
            if delimiter == "(":
                parens += 1
            elif delimiter == ")":
                parens = max(0, parens - 1)
            elif delimiter == "<":
                angles += 1
            elif delimiter == ">":
                angles = max(0, angles - 1)
            elif parens == angles == 0:
                yield start, token.start()
                start = token.end()
    yield start, len(sql)


def _column_ddl_edits(body: str, code: str) -> Iterator[tuple[int, int, str]]:
    last_column_end = None
    for start, end in _ddl_item_spans(body):
        if _DDL_WATERMARK_RE.match(body, start, end):
            if end < len(body):
                end += 1  # Remove the comma after a watermark before another item.
            elif last_column_end is not None:
                yield last_column_end, last_column_end + 1, " "
            yield start, end, blank_non_newlines(body[start:end])
            continue

        last_column_end = end
        type_end = start
        if column_type := _DDL_TYPE_RE.match(body, start, end):
            type_end = column_type.end()
            if column_type[1].upper() == "AGG_STATE" and (
                opening := _DDL_TYPE_ANGLE_RE.match(code, type_end, end)
            ):
                depth = 1
                for angle in _DDL_ANGLE_RE.finditer(code, opening.end(), end):
                    depth += 1 if angle[0] == "<" else -1
                    if depth == 0:
                        type_end = angle.end()
                        break
                else:
                    continue  # Keep an unbalanced type visible to sqlglot.
            type_start = column_type.start(1)
            yield type_start, type_end, "STRING" + "\n" * body.count("\n", type_start, type_end)

        for agg in _DDL_AGG_RE.finditer(code, type_end, end):
            yield agg.start(1), agg.end(1), " " * len(agg[1])


def _normalize_table_ddl(sql: str, column_start: int) -> str:
    """Translate engine-specific DDL into syntax sqlglot can validate."""
    body, column_end, closed = extract_balanced_parens_checked(sql, column_start)
    if not closed:
        return sql
    code = "".join(
        sql[start:end] if kind == "code" else blank_non_newlines(sql[start:end])
        for kind, start, end in iter_sql_segments(sql)
    )
    offset = column_start + 1
    edits = [
        (offset + start, offset + end, replacement)
        for start, end, replacement in _column_ddl_edits(body, code[offset:column_end])
    ]
    # Older sqlglot versions support DUPLICATE KEY but cannot parse the equivalent key list syntax
    # on an AGGREGATE KEY table. Catalog metadata always comes from the original SQL.
    edits.extend(
        (m.start(), m.end(), "DUPLICATE") for m in _DDL_AGG_KEY_RE.finditer(code, column_end + 1)
    )
    partitions = list(_DDL_PARTITION_RE.finditer(code, column_end + 1))
    if partitions:
        # The PRIMARY KEY property parser consumes a following PARTITION BY as an index option.
        # DUPLICATE KEY keeps the partition clause available to the table property parser.
        edits.extend(
            (m.start(), m.end(), "DUPLICATE")
            for m in _DDL_PRIMARY_KEY_RE.finditer(code, column_end + 1, partitions[0].start())
        )
    for part in partitions:
        _, key_end, closed = extract_balanced_parens_checked(sql, part.end())
        if not closed:
            continue
        part_open = _OPEN_PAREN_RE.match(code, key_end + 1)
        if part_open is None:
            continue
        start = part_open.end() - 1
        if empty := _CLOSE_PAREN_RE.match(code, start + 1):
            if part[1]:
                edits.append((part.start(1), part.end(1), blank_non_newlines(part[1])))
            edits.append((part.start(2), part.end(2), blank_non_newlines(part[2])))
            edits.append((start, empty.end(), blank_non_newlines(sql[start : empty.end()])))
            continue

        pos = start + 1
        while values := _DDL_PARTITION_VALUES_RE.match(code, pos):
            bound_start = values.end()
            if maxvalue := _DDL_MAXVALUE_RE.match(code, bound_start):
                edits.append((bound_start, maxvalue.end(), "(MAXVALUE)"))
                bound_end = maxvalue.end()
            elif range_start := _DDL_RANGE_START_RE.match(code, bound_start):
                _, lower_end, lower_closed = extract_balanced_parens_checked(sql, range_start.end())
                upper = _DDL_RANGE_UPPER_RE.match(code, lower_end + 1) if lower_closed else None
                if upper is None:
                    break
                _, upper_end, upper_closed = extract_balanced_parens_checked(sql, upper.end() - 1)
                close = _DDL_RANGE_END_RE.match(code, upper_end + 1) if upper_closed else None
                if close is None:
                    break
                # Translate the bracketed interval to a parenthesized bound with both endpoints.
                bound_end = close.end()
                edits.extend(((bound_start, bound_start + 1, "LESS THAN ("), (bound_end - 1, bound_end, ")")))
            elif code[bound_start] == "(":
                _, close_idx, bound_closed = extract_balanced_parens_checked(sql, bound_start)
                if not bound_closed:
                    break
                bound_end = close_idx + 1
            else:
                break
            if props := _DDL_PARTITION_PROPERTIES_RE.match(sql, bound_end):
                edits.append((props.start(), props.end(), blank_non_newlines(props[0])))
                bound_end = props.end()
            following = _DDL_NEXT_PARTITION_RE.match(code, bound_end)
            if following is None:
                break
            pos = following.end()

    if not edits:
        return sql
    chunks: list[str] = []
    pos = 0
    for start, end, replacement in sorted(set(edits)):
        chunks.extend((sql[pos:start], replacement))
        pos = end
    chunks.append(sql[pos:])
    return "".join(chunks)


def _parse_bare_drop_partitions(
    sql: str, candidates: list[str | None],
) -> tuple[exp.Expression | None, str, str | None]:
    if not (match := _BARE_DROP_PARTITIONS_RE.fullmatch(sql)):
        expr, dialect, error = _parse_with_dialects(sql, candidates)
        if isinstance(expr, exp.Alter):
            return expr, dialect, None
        return None, dialect, error or "Malformed DROP PARTITION syntax."

    # Older sqlglot versions parse a single DROP action but cannot parse repeated DROP actions.
    # The full match validates every action and separator before parsing the actions individually.
    alter = None
    dialect = candidates[0] or "generic"
    start, end = match.span("actions")
    for action in _DROP_PARTITION_ACTION_RE.finditer(sql, start, end):
        exists = f"{action[1]} " if action[1] else ""
        prefix = sql[:start] + blank_non_newlines(sql[start:action.start()])
        action_sql = f"{prefix}DROP {exists}PARTITION ({action[2]})"
        expr, used_dialect, error = _parse_with_dialects(action_sql, candidates)
        if not isinstance(expr, exp.Alter):
            return None, used_dialect, error or "Malformed DROP PARTITION syntax."
        if alter is None:
            alter, dialect = expr, used_dialect
        else:
            for drop in expr.args["actions"]:
                alter.append("actions", drop)
    return alter, dialect, None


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
    sql: str, file_path: str = "<memory>", start_line: int = 1, end_line: int | None = None,
    dialect: str = "auto", pre_sanitized: str | None = None, used_templates: bool | None = None,
    default_catalog: str | None = None, default_database: str | None = None,
    dropped_template_branch_lines: tuple[int, ...] = (),
    *,
    pre_stripped: str | None = None,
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

    stripped_sql = pre_stripped if pre_stripped is not None else strip_non_hint_comments(sanitized_sql)
    stored_sanitized = sql if stripped_sql == sql else stripped_sql
    candidates = _dialect_candidates(stripped_sql, dialect)

    table_ddl = TABLE_DDL_HEADER_RE.match(stripped_sql)
    ddl_check_sql = stripped_sql
    drop = _DROP_PARTITION_HEAD_RE.match(stripped_sql)
    bare_drop = drop is not None and _PAREN_DROP_PARTITION_RE.match(stripped_sql, drop.end()) is None
    if (
        table_ddl
        and (open_paren := _OPEN_PAREN_RE.match(stripped_sql, table_ddl.end()))
        and (
            _DDL_PARTITION_RE.search(stripped_sql)
            or _DDL_AGG_KEY_RE.search(stripped_sql)
            or _DDL_AGG_RE.search(stripped_sql)
            or _DDL_COLUMN_EXTENSION_RE.search(stripped_sql, open_paren.end())
        )
    ):
        ddl_check_sql = _normalize_table_ddl(stripped_sql, open_paren.end() - 1)
    if bare_drop:
        expr, used_dialect, last_error = _parse_bare_drop_partitions(stripped_sql, candidates)
    else:
        expr, used_dialect, last_error = _parse_with_dialects(ddl_check_sql, candidates)
        if ddl_check_sql != stripped_sql and not isinstance(expr, exp.Create):
            expr, used_dialect, last_error = _parse_with_dialects(stripped_sql, candidates)

    used_syntax_normalization = False
    if not bare_drop and ((expr is None and last_error is not None) or isinstance(expr, exp.Command)):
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
        sql=sql, expression=expr, file_path=file_path, start_line=start_line, end_line=end_line,
        dialect=used_dialect, parse_error=last_error if expr is None else None,
        used_template_preprocessing=has_tmpl, used_syntax_normalization=used_syntax_normalization,
        sanitized_sql=stored_sanitized, default_catalog=default_catalog,
        default_database=default_database, dropped_template_branch_lines=branch_lines,
    )


def _parse_variant_statements(
    variant_content: str, orig_lines: list[str], file_path: str, dialect: str, supp: Any,
    indeterminate_lines: list[int], is_branch_variant: bool, force_templated: bool,
    seen_spans: set[tuple[str, int, int, str | None, str | None]],
) -> list[ParsedStatement]:
    sanitized_content, _, pre_dropped = preprocess_sql_templates_detailed(
        variant_content, limit_placeholder="?",
    )
    all_indet = sorted(set(indeterminate_lines) | set(pre_dropped))
    san_spans = split_statements(sanitized_content)
    if all_indet and not san_spans:
        return [
            ParsedStatement(
                sql="", expression=None, file_path=file_path, start_line=all_indet[0],
                end_line=all_indet[-1], dialect=dialect, used_template_preprocessing=True,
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
            catalog_name = _use_identifier(m_cat[1]).name
            if not is_template_value(catalog_name):
                cur_catalog = catalog_name
                cur_database = None
        else:
            m_db = _USE_DB_RE.match(clean_single)
            if m_db:
                database_name = _use_identifier(m_db[2] or m_db[1]).name
                catalog_name = _use_identifier(m_db[1]).name if m_db[2] else None
                if not is_template_value(database_name) and (
                    catalog_name is None or not is_template_value(catalog_name)
                ):
                    if catalog_name is not None:
                        cur_catalog = catalog_name
                    cur_database = database_name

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
            raw_sql, file_path=file_path, start_line=start_line, end_line=end_line, dialect=dialect,
            pre_sanitized=san_sql, pre_stripped=clean_single,
            used_templates=force_templated
            or bool(_TMPL_TOKEN_RE.search(raw_sql))
            or bool(stmt_dropped),
            default_catalog=cur_catalog, default_database=cur_database,
            dropped_template_branch_lines=stmt_dropped,
        )
        stmt.is_branch_variant = is_branch_variant
        stmt.suppressions = supp
        parsed.append(stmt)
    return parsed


def parse_sql_text(
    content: str, file_path: str = "<memory>", dialect: str = "auto",
) -> list[ParsedStatement]:
    """Parse raw SQL text into `ParsedStatement` objects (expanding Jinja conditional branches)."""
    supp = parse_suppressions(content)
    raw_variants, indet_lines = expand_jinja_branches(content)
    orig_lines = content.splitlines()
    force_tmpl = len(raw_variants) > 1 or bool(indet_lines)
    seen_spans: set[tuple[str, int, int, str | None, str | None]] = set()

    parsed = _parse_variant_statements(
        raw_variants[0], orig_lines, file_path, dialect, supp, indet_lines, is_branch_variant=False,
        force_templated=force_tmpl, seen_spans=seen_spans,
    )
    for var_content in raw_variants[1:]:
        parsed.extend(
            _parse_variant_statements(
                var_content, orig_lines, file_path, dialect, supp, [], is_branch_variant=True,
                force_templated=True, seen_spans=seen_spans,
            )
        )
    return parsed


def _read_sql_text(path: Path) -> str:
    """Decode a SQL file as UTF-8 (with or without BOM), then GB18030 (GBK/GB2302 superset) and latin-1.

    Legacy Chinese warehouse repositories commonly contain GBK-encoded SQL files; decoding must never
    abort an audit run.
    """
    return _decode_sql_text(path.read_bytes())


def _parse_file_batch_worker(
    batch: list[_FileTask], dialect: str,
) -> list[tuple[int, list[ParsedStatement]]]:
    """Worker helper executed in a subprocess to parse a batch of uncached SQL files."""
    out: list[tuple[int, list[ParsedStatement]]] = []
    for idx, file_path, rel_path, content, _ in batch:
        if content is None:
            content = _read_sql_text(file_path)
        stmts = parse_sql_text(content, file_path=rel_path, dialect=dialect)
        out.append((idx, stmts))
    return out


def parse_sql_files(
    target: str | Path, dialect: str = "auto", base_dir: Path | None = None,
    exclude_patterns: list[str] | None = None, use_cache: bool = True, jobs: int | None = None,
    ddl_only_except: set[str] | None = None, discovered_files: list[Path] | None = None,
) -> list[ParsedStatement]:
    """Discover and parse `.sql` files under `target` (optionally skipping non-DDL outside `ddl_only_except`)."""
    target_path = Path(target)
    target_stat = _target_stat(target)
    single_file = S_ISREG(target_stat.st_mode)
    root = base_dir or (target_path.parent if single_file else target_path)
    entries = (
        _discover_sql_entries(target_path, exclude_patterns, target_stat=target_stat)
        if discovered_files is None else [(path, None) for path in discovered_files]
    )

    slot_results: list[list[ParsedStatement] | None] = [None] * len(entries)
    uncached: list[_FileTask] = []
    cache_enabled = use_cache and parse_cache_enabled()
    if cache_enabled:
        load_parse_cache_bundle(root, dialect)

    for idx, (file_path, stat_sig) in enumerate(entries):
        try:
            rel_path = file_path.relative_to(root).as_posix()
        except ValueError:
            rel_path = file_path.as_posix()

        if cache_enabled and stat_sig is None:
            try:
                st = target_stat if file_path == target_path else file_path.stat()
                stat_sig = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass

        content = None
        if ddl_only_except is not None and rel_path not in ddl_only_except:
            content = _read_sql_text(file_path)
            if not _DDL_FILE_HINT_RE.search(content):
                continue

        if cache_enabled and stat_sig is not None:
            cached = get_cached_file_statements(
                file_path, rel_path, dialect, stat_sig=stat_sig, persist_disk=False,
            )
            if cached is not None:
                slot_results[idx] = cached
                continue
        uncached.append((idx, file_path, rel_path, content, stat_sig))

    worker_count = max(1, jobs) if jobs is not None else min(os.cpu_count() or 4, 8)
    windows = sys.platform == "win32"
    if worker_count > 1 and len(uncached) >= (128 if windows else 32):
        num_batches = min(len(uncached) // (16 if windows else 1), worker_count * 4)
        batches = [uncached[i::num_batches] for i in range(num_batches)]
        try:
            with ProcessPoolExecutor(max_workers=min(worker_count, num_batches)) as pool:
                for batch_out in pool.map(
                    _parse_file_batch_worker, batches, [dialect] * len(batches),
                ):
                    for idx, stmts in batch_out:
                        slot_results[idx] = stmts
        except (OSError, RuntimeError, pickle.PickleError):  # RuntimeError includes RecursionError.
            pass

    bundle_entries = []
    for idx, file_path, rel_path, content, stat_sig in uncached:
        file_stmts = slot_results[idx]
        if file_stmts is None:
            if content is None:
                content = _read_sql_text(file_path)
            file_stmts = parse_sql_text(content, file_path=rel_path, dialect=dialect)
            slot_results[idx] = file_stmts
        if cache_enabled and stat_sig is not None:
            put_cached_file_statements(
                file_path, rel_path, dialect, file_stmts, stat_sig=stat_sig, persist_disk=False,
            )
            bundle_entries.append((file_path, rel_path, stat_sig, file_stmts))
    if bundle_entries:
        save_parse_cache_bundle(root, dialect, bundle_entries)

    results: list[ParsedStatement] = []
    for file_stmts in slot_results:
        if file_stmts:
            results.extend(file_stmts)
    return results


def find_line_in_statement(
    stmt: ParsedStatement, pattern: str | re.Pattern[str], min_line: int | None = None,
) -> int:
    """Locate the 1-based line number of `pattern` inside a statement."""
    start = max(0, (min_line if min_line is not None else stmt.start_line) - stmt.start_line)
    if isinstance(pattern, str):
        needle = pattern.lower()
        lines = stmt.get_lower_lines()
        match = next((i for i in range(start, len(lines)) if needle in lines[i]), 0)
    else:
        lines = stmt.get_lines()
        match = next((i for i in range(start, len(lines)) if pattern.search(lines[i])), 0)
    return stmt.start_line + match
