"""Offline metadata catalog builder from Doris, StarRocks, Paimon, and Flink DDL."""

from __future__ import annotations

import re
from dataclasses import replace
from itertools import chain
from typing import Any

from sqlglot import exp

from .models import (
    Catalog,
    ColumnInfo,
    ParsedStatement,
    TableSchema,
    format_table_ref,
    normalize_type_family,
)
from .parser import _ddl_item_spans
from .sql_scanner import (
    TABLE_DDL_HEADER_RE,
    blank_non_newlines,
    blank_sql_comments,
    extract_balanced_parens_checked,
    has_balanced_parens,
    iter_sql_segments,
)

_MODEL_KEY_RE = re.compile(
    r"\b(DUPLICATE|UNIQUE|AGGREGATE|PRIMARY)\s+KEY\s*\(([^)]*)\)", re.IGNORECASE | re.DOTALL,
)
_PARTITION_BY_KW_RE = re.compile(r"\bPARTITION(?:ED)?\s+BY\b", re.IGNORECASE)
_PARTITION_RANGE_LIST_RE = re.compile(r"^\s*(?:RANGE|LIST)\b\s*", re.IGNORECASE)
_PARTITION_DATE_TRUNC_RE = re.compile(r"^\s*DATE_TRUNC\b\s*", re.IGNORECASE)
_IDENT_RE = re.compile(r"^[`\w.]+$")
_DISTRIBUTED_HASH_RE = re.compile(
    r"\bDISTRIBUTED\s+BY\s+HASH\s*\(([^)]+)\)(?:\s*BUCKETS\s+(AUTO|\d+))?",
    re.IGNORECASE | re.DOTALL,
)
_DISTRIBUTED_RANDOM_RE = re.compile(
    r"\bDISTRIBUTED\s+BY\s+RANDOM\b(?:\s+BUCKETS\s+(AUTO|\d+))?", re.IGNORECASE | re.DOTALL,
)
_KV_PAIR_RE = re.compile(
    r"""['"]([^'"]+)['"]\s*=\s*['"]([^'"]*)['"]""", re.DOTALL,
)
_TABLE_COMMENT_RE = re.compile(
    r"\bCOMMENT\s*=?\s*(['\"])((?:\\.|\1\1|(?!\1).)*)\1", re.IGNORECASE | re.DOTALL,
)
_COL_COMMENT_RE = re.compile(
    r"\bCOMMENT\s+(['\"])((?:\\.|\1\1|(?!\1).)*)\1", re.IGNORECASE | re.DOTALL,
)
_COMMENT_KW_RE = re.compile(r"\bCOMMENT\b", re.IGNORECASE)
_WITH_PROPERTIES_RE = re.compile(r"\bWITH\s*\(", re.IGNORECASE)
_TABLE_PROPERTIES_RE = re.compile(r"\b(?:TBL)?PROPERTIES\s*\(", re.IGNORECASE)
_CONSTRAINT_RE = re.compile(
    r"^\s*(?:PRIMARY|UNIQUE|CONSTRAINT|FOREIGN|CHECK|WATERMARK|PERIOD)\b|^\s*(?:KEY|INDEX)\s+(?:\w+\s+)?\(",
    re.IGNORECASE,
)
_COLUMN_DEF_RE = re.compile(r'^\s*(`(?:``|[^`])+`|"(?:""|[^"])+"|\w+)\s+(.+)$', re.DOTALL)
_COLUMN_TYPE_RE = re.compile(
    r"^(?:(DOUBLE)\s+PRECISION|(NATIONAL\s+CHARACTER|CHARACTER|CHAR|BIT)\s+VARYING|([A-Za-z_]\w*))\b",
    re.IGNORECASE,
)
_TYPE_ARGUMENTS_RE = re.compile(r"\s*([(<])")
_TYPE_SUFFIX_RE = re.compile(r"\s+(?:UNSIGNED|SIGNED|(?:WITH(?:\s+LOCAL)?|WITHOUT)\s+TIME\s+ZONE)\b", re.IGNORECASE)
_ANGLE_RE = re.compile(r"[<>]")
_PAREN_RE = re.compile(r"[()]")
_NOT_NULL_RE = re.compile(r"\bNOT\s+NULL\b", re.IGNORECASE)
_COLUMN_BLOCK_RE = re.compile(r"\s*(?:LIKE\s*)?\(", re.IGNORECASE)
_AS_QUERY_RE = re.compile(r"\bAS\s+(?:SELECT|WITH)\b", re.IGNORECASE)


def _strip_ident(name: str) -> str:
    name = name.strip()
    if len(name) >= 2 and name[0] == name[-1] and name[0] in "`\"'":
        return name[1:-1].replace(name[0] * 2, name[0])
    return name.strip("`\"'")


def _split_dotted_name(raw: str) -> list[str]:
    """Split a possibly backtick-quoted dotted name (`db`.`tbl`) into unquoted parts."""
    return [_strip_ident(part) for part in raw.split(".")]


def _blank_string_literals(text: str) -> str:
    if "'" not in text and '"' not in text and "$$" not in text:
        return text
    return "".join(
        blank_non_newlines(text[start:end]) if kind in {"single", "double", "dollar"}
        else text[start:end]
        for kind, start, end in iter_sql_segments(text)
    )


def _first_bare_identifier(args_text: str) -> str | None:
    """Return the first unquoted identifier among comma-separated expression arguments."""
    for arg in _split_top_level_commas(args_text):
        token = arg.strip()
        if token and re.fullmatch(r"`?\w+`?", token):
            return _strip_ident(token)
    return None


def _partition_columns_from_expression(expr_text: str) -> list[str]:
    """Resolve the partition column from `date_trunc(c2, 'day')` / `date_trunc('day', ts)` style specs."""
    func = re.match(r"^\s*[A-Za-z_]\w*\s*\(", expr_text)
    if func:
        inner, _, _ = extract_balanced_parens_checked(expr_text, func.end() - 1)
        col = _first_bare_identifier(inner)
    else:
        col = _first_bare_identifier(expr_text)
    return [col] if col else []


def _partition_spec(text: str) -> list[tuple[str, str | None]]:
    """Extract `[(column, declared_type_or_None)]` from the first `PARTITION[ED] BY` clause.

    Handles Doris/StarRocks `PARTITION BY RANGE(dt) ()`, `AUTO PARTITION BY RANGE(date_trunc(c2, 'day'))`,
    StarRocks expression partitioning `PARTITION BY date_trunc('day', ts)`, Hive/MaxCompute typed
    partitions `PARTITIONED BY (ds STRING)`, and `PARTITIONED BY dt` without parentheses.
    """
    match = _PARTITION_BY_KW_RE.search(text)
    if not match:
        return []
    rest = _PARTITION_DATE_TRUNC_RE.sub(
        "", _PARTITION_RANGE_LIST_RE.sub("", text[match.end() :], count=1), count=1
    )
    stripped = rest.lstrip()
    if not stripped.startswith("("):
        func = re.match(r"^\s*[A-Za-z_]\w*\s*\(", rest)
        if func:
            return [(col, None) for col in _partition_columns_from_expression(rest)]
        ident = re.match(r"^\s*([`\w]+)", rest)
        return [(_strip_ident(ident.group(1)), None)] if ident else []

    inner, _, _ = extract_balanced_parens_checked(rest, rest.index("("))
    spec: list[tuple[str, str | None]] = []
    for item in _split_top_level_commas(inner):
        item = item.strip()
        if not item:
            continue
        if item[0] in "'\"" or re.match(r"^[A-Za-z_]\w*\s*\(", item):
            spec.extend((col, None) for col in _partition_columns_from_expression(item))
            continue
        name = _strip_ident(item.split()[0])
        type_match = re.match(r"^\s*[`\w]+\s+([A-Za-z_][\w()]*)", item)
        spec.append((name, type_match.group(1) if type_match else None))
    return spec


def _split_top_level_commas(text: str) -> list[str]:
    """Split a comma-separated DDL body respecting parentheses, generic types, and quotes."""
    return [item for start, end in _ddl_item_spans(text) if (item := text[start:end].strip())]


def _column_type(rest: str) -> tuple[str, str]:
    match = _COLUMN_TYPE_RE.match(rest)
    if not match:
        return rest.split()[0], "UNKNOWN"
    end = match.end()
    if args := _TYPE_ARGUMENTS_RE.match(rest, end):
        open_idx = args.end() - 1
        if args[1] == "(":
            _, close_idx, closed = extract_balanced_parens_checked(rest, open_idx)
            if closed:
                end = close_idx + 1
        else:
            depth = 0
            for kind, start, stop in iter_sql_segments(rest, start_pos=open_idx):
                if kind != "code":
                    continue
                for angle in _ANGLE_RE.finditer(rest, start, stop):
                    depth += 1 if angle[0] == "<" else -1
                    if depth == 0:
                        end = angle.end()
                        break
                if end > open_idx:
                    break
    if suffix := _TYPE_SUFFIX_RE.match(rest, end):
        end = suffix.end()
    raw_type = " ".join(rest[:end].split())
    if match[1]:
        family = "FLOAT"
    elif match[2]:
        family = "STRING" if match[2].upper() != "BIT" else "UNKNOWN"
    else:
        family = normalize_type_family(match[3])
    return ("COMPUTED" if raw_type.upper() == "AS" else raw_type), family


def _parse_columns_from_body(body: str) -> dict[str, ColumnInfo]:
    """Parse columns from inside `CREATE TABLE (...)` using balanced splitting."""
    columns: dict[str, ColumnInfo] = {}
    # Table-level constraints only: a column literally named `key` / `index` must stay a column
    # (`key VARCHAR(10)` is a column, `KEY idx_name (col)` is an index definition).
    for item in _split_top_level_commas(body):
        if _CONSTRAINT_RE.match(item):
            continue

        # Extract column name and remainder
        col_match = _COLUMN_DEF_RE.match(item)
        if not col_match:
            continue

        col_name = _strip_ident(col_match.group(1))
        rest = col_match.group(2).strip()

        code = _blank_string_literals(rest)
        comment = _find_comment(rest, code, _COL_COMMENT_RE)
        nullable = not _NOT_NULL_RE.search(code)
        raw_type, normalized_type = _column_type(rest)

        columns[col_name] = ColumnInfo(
            name=col_name, data_type=raw_type, normalized_type=normalized_type, comment=comment,
            nullable=nullable,
        )

    return columns


def _extract_properties_block(sql: str, code: str, pattern: re.Pattern[str]) -> dict[str, str]:
    """Extract key/value pairs from a table properties clause."""
    props: dict[str, str] = {}
    for match in pattern.finditer(code):
        block, _, _ = extract_balanced_parens_checked(sql, match.end() - 1)
        for k, v in _KV_PAIR_RE.findall(block):
            props[k] = v
    return props


def _detect_engine(sql: str, props: dict[str, str], dialect: str) -> str:
    """Detect engine (`paimon`, `flink`, `doris`, `starrocks`, or `generic`)."""
    connector = props.get("connector", "").lower()
    if connector == "paimon" or "changelog-producer" in props or "snapshot.time-retained" in props:
        return "paimon"
    if connector or re.search(r"\bWATERMARK\s+FOR\b", sql, re.IGNORECASE):
        return "flink"
    if dialect == "starrocks":
        return "starrocks"
    if re.search(r"\b(DUPLICATE|UNIQUE|AGGREGATE)\s+KEY\b", sql, re.IGNORECASE) or re.search(
        r"\bDISTRIBUTED\s+BY\b", sql, re.IGNORECASE
    ):
        return "doris"
    if dialect == "doris":
        return "doris"
    return "generic"


def _extract_columns_from_ast(expr: exp.Expression | None) -> dict[str, ColumnInfo]:
    """Attempt column extraction from sqlglot `exp.Create` AST."""
    if not isinstance(expr, exp.Create):
        return {}
    schema_node = expr.this
    if not isinstance(schema_node, exp.Schema):
        return {}

    columns: dict[str, ColumnInfo] = {}
    for col_def in schema_node.expressions:
        if not isinstance(col_def, exp.ColumnDef):
            continue
        col_name = col_def.name
        if not col_name:
            continue
        raw_type = col_def.kind.sql() if col_def.kind else "UNKNOWN"
        comment: str | None = None
        nullable = True
        for constraint in col_def.constraints or []:
            kind = constraint.kind
            if isinstance(kind, exp.CommentColumnConstraint):
                comment_lit = kind.this
                comment = comment_lit.name if hasattr(comment_lit, "name") else str(comment_lit)
            elif isinstance(kind, exp.NotNullColumnConstraint):
                nullable = not kind.args.get("allow_null", False)
        columns[col_name] = ColumnInfo(
            name=col_name, data_type=raw_type, normalized_type=normalize_type_family(raw_type),
            comment=comment, nullable=nullable,
        )
    return columns


def _strip_parenthesized_blocks(text: str) -> str:
    """Replace top-level parenthesized blocks with spaces, respecting SQL quoting."""
    parts: list[str] = []
    depth = last_end = 0
    for kind, start, end in iter_sql_segments(text):
        if kind != "code":
            continue
        for paren in _PAREN_RE.finditer(text, start, end):
            if paren[0] == "(":
                if depth == 0:
                    parts.extend((text[last_end : paren.start()], " "))
                depth += 1
            elif depth:
                depth -= 1
                if depth == 0:
                    last_end = paren.end()
    if depth == 0:
        parts.append(text[last_end:])
    return "".join(parts)


def _find_comment(text: str, code: str, pattern: re.Pattern[str]) -> str | None:
    for keyword in _COMMENT_KW_RE.finditer(code):
        if match := pattern.match(text, keyword.start()):
            return match[2]
    return None


def _extract_table_comment(after_cols_sql: str) -> str | None:
    stripped = _strip_parenthesized_blocks(after_cols_sql)
    return _find_comment(stripped, _blank_string_literals(stripped), _TABLE_COMMENT_RE)


def _ddl_source_sql(stmt: ParsedStatement) -> str:
    return stmt.sanitized_sql or stmt.sql


def parse_table_ddl(stmt: ParsedStatement) -> TableSchema | None:
    """Parse a `CREATE TABLE` (or Spark `REPLACE TABLE`) statement into a `TableSchema`, or return `None`."""
    src_sql = _ddl_source_sql(stmt)
    if stmt._ddl_cache_sql == src_sql:
        return stmt._ddl_cache_val
    result = _parse_table_ddl_impl(stmt, src_sql)
    stmt._ddl_cache_sql = src_sql
    stmt._ddl_cache_val = result
    stmt._is_create_tbl_cache = None
    return result


def _parse_table_ddl_impl(stmt: ParsedStatement, src_sql: str) -> TableSchema | None:
    if stmt.parse_error:
        return None
    # Comments are blanked (same length) so `IF NOT EXISTS /* c */ t` and column lists with
    # `-- a, b, c` comments are parsed from their code tokens only.
    clean = blank_sql_comments(src_sql)
    header_match = TABLE_DDL_HEADER_RE.match(clean)
    if not header_match:
        return None

    parts = _split_dotted_name(header_match.group(1))
    catalog_name = parts[-3] if len(parts) >= 3 else stmt.default_catalog
    database = parts[-2] if len(parts) >= 2 else stmt.default_database
    table_name = parts[-1]
    if not _IDENT_RE.fullmatch(table_name) or table_name.lower() == "__lh_var__":
        # `${var}`-only names carry no schema information; never register a placeholder table
        return None

    # Locate column definition block `( ... )` right after table name
    after_header_idx = header_match.end()
    columns: dict[str, ColumnInfo] = {}
    after_cols_idx = after_header_idx
    if opening := _COLUMN_BLOCK_RE.match(clean, after_header_idx):
        body, close_idx, closed_ok = extract_balanced_parens_checked(clean, opening.end() - 1)
        if not closed_ok:
            return None
        columns = _parse_columns_from_body(body)
        after_cols_idx = close_idx + 1

    if not columns:
        columns = _extract_columns_from_ast(stmt.expression)

    code = _blank_string_literals(clean)
    if not columns:
        # Let CTAS inference handle query output when no column definitions were supplied.
        expr = stmt.expression
        if isinstance(expr, exp.Create) and expr.expression is not None:
            return None
        if _AS_QUERY_RE.search(_strip_parenthesized_blocks(code[after_cols_idx:])):
            return None
        if expr is None and not re.search(r"\bLIKE\b", code[after_header_idx:], re.IGNORECASE):
            return None

    properties = _extract_properties_block(clean, code, _WITH_PROPERTIES_RE)
    properties.update(_extract_properties_block(clean, code, _TABLE_PROPERTIES_RE))
    engine = _detect_engine(code, properties, stmt.dialect)

    # Table model and key columns
    table_model = "UNKNOWN"
    key_columns: list[str] = []
    model_match = _MODEL_KEY_RE.search(code)
    if model_match:
        table_model = model_match.group(1).upper()
        key_columns = [
            _strip_ident(c)
            for c in _split_top_level_commas(model_match.group(2))
            if _strip_ident(c)
        ]
    elif "primary-key" in properties:
        table_model = "PRIMARY"

    if not key_columns and "primary-key" in properties:
        key_columns = [
            _strip_ident(c) for c in properties["primary-key"].split(",") if _strip_ident(c)
        ]

    # Partition columns (expression partitioning resolves to the underlying column)
    partition_spec = _partition_spec(code[after_cols_idx:]) or _partition_spec(code)
    partition_columns = [col for col, _ in partition_spec if col]

    # Hive/MaxCompute/Spark declare partition columns with a type outside the column list
    existing = {c.lower() for c in columns}
    for col, declared_type in partition_spec:
        if declared_type and col and col.lower() not in existing:
            columns[col] = ColumnInfo(
                name=col, data_type=declared_type,
                normalized_type=normalize_type_family(declared_type),
            )
            existing.add(col.lower())

    # Bucket columns & count (Doris/StarRocks DISTRIBUTED BY, or Paimon WITH)
    bucket_columns: list[str] = []
    bucket_count: int | str | None = None

    dist_hash = _DISTRIBUTED_HASH_RE.search(code)
    if dist_hash:
        bucket_columns = [_strip_ident(c) for c in dist_hash.group(1).split(",") if _strip_ident(c)]
        raw_b = dist_hash.group(2).upper() if dist_hash.group(2) else "AUTO"
        bucket_count = "AUTO" if raw_b == "AUTO" else int(raw_b)
    else:
        dist_rand = _DISTRIBUTED_RANDOM_RE.search(code)
        if dist_rand:
            raw_b = (dist_rand[1] or "AUTO").upper()
            bucket_count = "AUTO" if raw_b == "AUTO" else int(raw_b)
        elif "bucket" in properties:
            raw_b = properties["bucket"].strip()
            try:
                bucket_count = int(raw_b)
            except ValueError:
                bucket_count = raw_b
            if "bucket-key" in properties:
                bucket_columns = [
                    _strip_ident(c) for c in properties["bucket-key"].split(",") if _strip_ident(c)
                ]

    # Table-level comment (valid anywhere in table options after columns)
    table_comment = _extract_table_comment(clean[after_cols_idx:])

    return TableSchema(
        name=table_name, database=database, engine=engine, table_model=table_model, columns=columns,
        key_columns=key_columns, partition_columns=partition_columns, bucket_columns=bucket_columns,
        bucket_count=bucket_count, properties=properties, comment=table_comment,
        source_file=stmt.file_path, start_line=stmt.start_line, raw_sql=stmt.sql,
        catalog_name=catalog_name,
    )


def is_create_table_statement(stmt: ParsedStatement) -> bool:
    """True for a validated column DDL, including those with template table names."""
    if parse_table_ddl(stmt) is not None:
        return True
    if stmt._is_create_tbl_cache is None:
        stmt._is_create_tbl_cache = _is_column_ddl(stmt)
    return stmt._is_create_tbl_cache


def _is_column_ddl(stmt: ParsedStatement) -> bool:
    if stmt.parse_error:
        return False
    clean = blank_sql_comments(_ddl_source_sql(stmt))
    header_match = TABLE_DDL_HEADER_RE.match(clean)
    if not header_match:
        return False
    opening = _COLUMN_BLOCK_RE.match(clean, header_match.end())
    if opening is None or not has_balanced_parens(clean):
        return False
    body, _, closed_ok = extract_balanced_parens_checked(clean, opening.end() - 1)
    return closed_ok and bool(_parse_columns_from_body(body))


_ALTER_TABLE_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?([`\w.]+)\s+(.+)$", re.IGNORECASE | re.DOTALL,
)
_ALTER_OR_COMMENT_START_RE = re.compile(r"^\s*(?:ALTER\b|/\*|--|#)", re.IGNORECASE)
_ALTER_ADD_PARENS_RE = re.compile(
    r"^\s*ADD\s+(?:COLUMNS?\s+)?(?:IF\s+NOT\s+EXISTS\s+)?\(", re.IGNORECASE,
)
_ALTER_ADD_SINGLE_RE = re.compile(
    r"^\s*ADD\s+(?!(?:PARTITION|ROLLUP|TEMPORARY\s+PARTITION)\b)"
    r"(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_ALTER_DROP_COL_RE = re.compile(
    r"^\s*DROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?(`[^`]+`|\"[^\"]+\"|\w+)\s*$", re.IGNORECASE,
)
_ALTER_RENAME_COL_RE = re.compile(
    r"^\s*RENAME\s+COLUMN\s+(`[^`]+`|\"[^\"]+\"|\w+)\s+(?:TO\s+)?(`[^`]+`|\"[^\"]+\"|\w+)\s*$",
    re.IGNORECASE,
)
_ALTER_MODIFY_COL_RE = re.compile(
    r"^\s*MODIFY\s+(?:COLUMN\s+)?(.+)$", re.IGNORECASE | re.DOTALL,
)


def _find_col_key(columns: dict[str, ColumnInfo], target_col: str) -> str | None:
    target_low = _strip_ident(target_col).lower()
    for key in columns:
        if key.lower() == target_low:
            return key
    return None


def _sync_metadata_col_lists(schema: TableSchema, old_col: str, new_col: str | None) -> None:
    """Drop or rename `old_col` across `key_columns`, `partition_columns`, and `bucket_columns`."""
    old_low = old_col.lower()
    for attr in ("key_columns", "partition_columns", "bucket_columns"):
        cols = getattr(schema, attr)
        if new_col is None:
            setattr(schema, attr, [c for c in cols if c.lower() != old_low])
        else:
            setattr(schema, attr, [new_col if c.lower() == old_low else c for c in cols])


def _match_alter_table(stmt: ParsedStatement) -> re.Match[str] | None:
    sql = _ddl_source_sql(stmt)
    if not _ALTER_OR_COMMENT_START_RE.match(sql):
        return None
    clean = blank_sql_comments(sql).rstrip().removesuffix(";").rstrip()
    return _ALTER_TABLE_RE.match(clean)


def apply_alter_table(stmt: ParsedStatement, catalog: Catalog) -> bool:
    """Apply `ALTER TABLE ADD/DROP/RENAME/MODIFY COLUMN` mutations to an existing `Catalog` table."""
    match = _match_alter_table(stmt)
    return _apply_alter_table(stmt, catalog, match) if match else False


def _apply_alter_table(
    stmt: ParsedStatement, catalog: Catalog, match: re.Match[str],
    deferred_tables: set[str] | None = None,
) -> bool:
    parts = _split_dotted_name(match.group(1))
    full_ref = ".".join(parts)
    schema, _, _ = catalog.resolve_in_context(
        full_ref, default_catalog=stmt.default_catalog, default_database=stmt.default_database,
    )
    if schema is None or (deferred_tables and schema.full_name.lower() in deferred_tables):
        return False

    changed = False
    for action in _split_top_level_commas(match.group(2)):
        item = action.strip()
        if not item:
            continue

        add_parens = _ALTER_ADD_PARENS_RE.match(item)
        if add_parens:
            inner, _, _ = extract_balanced_parens_checked(item, add_parens.end() - 1)
            for col_name, col_info in _parse_columns_from_body(inner).items():
                if _find_col_key(schema.columns, col_name) is None:
                    schema.columns[col_name] = col_info
                    changed = True
            continue

        drop_m = _ALTER_DROP_COL_RE.match(item)
        if drop_m:
            existing_key = _find_col_key(schema.columns, drop_m.group(1))
            if existing_key is not None:
                del schema.columns[existing_key]
                _sync_metadata_col_lists(schema, existing_key, None)
                changed = True
            continue

        rename_m = _ALTER_RENAME_COL_RE.match(item)
        if rename_m:
            old_key = _find_col_key(schema.columns, rename_m.group(1))
            new_name = _strip_ident(rename_m.group(2))
            if old_key is not None and new_name:
                old_info = schema.columns.pop(old_key)
                schema.columns[new_name] = ColumnInfo(
                    name=new_name, data_type=old_info.data_type,
                    normalized_type=old_info.normalized_type, comment=old_info.comment,
                    nullable=old_info.nullable,
                )
                _sync_metadata_col_lists(schema, old_key, new_name)
                changed = True
            continue

        modify_m = _ALTER_MODIFY_COL_RE.match(item)
        if modify_m:
            for col_name, col_info in _parse_columns_from_body(modify_m.group(1)).items():
                existing_key = _find_col_key(schema.columns, col_name)
                if existing_key is not None:
                    old_info = schema.columns[existing_key]
                    schema.columns[existing_key] = ColumnInfo(
                        name=old_info.name, data_type=col_info.data_type,
                        normalized_type=col_info.normalized_type,
                        comment=col_info.comment
                        if col_info.comment is not None
                        else old_info.comment,
                        nullable=col_info.nullable,
                    )
                    changed = True
            continue

        add_single = _ALTER_ADD_SINGLE_RE.match(item)
        if add_single:
            for col_name, col_info in _parse_columns_from_body(add_single.group(1)).items():
                if _find_col_key(schema.columns, col_name) is None:
                    schema.columns[col_name] = col_info
                    changed = True

    if changed:
        schema._col_index = None
    return changed


def _query_ddl_schema(stmt: ParsedStatement, expr: exp.Create) -> TableSchema | None:
    tbl_node = expr.this.this if isinstance(expr.this, exp.Schema) else expr.this
    if not isinstance(tbl_node, exp.Table) or not tbl_node.name:
        return None
    is_view = (expr.kind or "").upper() == "VIEW"
    return TableSchema(
        name=tbl_node.name, catalog_name=tbl_node.catalog or stmt.default_catalog,
        database=tbl_node.db or stmt.default_database,
        engine="view" if is_view else stmt.dialect or "generic",
        table_model="VIEW" if is_view else "UNKNOWN", source_file=stmt.file_path,
        start_line=stmt.start_line, raw_sql=stmt.sql,
    )


def _name_query_columns(
    columns: dict[str, ColumnInfo], aliases: list[str],
) -> dict[str, ColumnInfo]:
    if aliases and len(aliases) == len(columns):
        return {name: replace(col, name=name) for name, col in zip(aliases, columns.values(), strict=True)}
    return columns


def _infer_query_columns(
    query: exp.Expression | None, stmt: ParsedStatement, catalog: Catalog,
    cte_sources: dict[str, TableSchema] | None = None,
) -> dict[str, ColumnInfo]:
    while isinstance(query, exp.Query):
        if query.ctes:
            cte_sources = dict(cte_sources or {})
            for cte in query.ctes:
                cols = _infer_query_columns(cte.this, stmt, catalog, cte_sources)
                cols = _name_query_columns(cols, cte.alias_column_names)
                cte_sources[cte.alias.lower()] = TableSchema(name=cte.alias, columns=cols)
        if not isinstance(query, (exp.Subquery, exp.SetOperation)):
            break
        query = query.this if isinstance(query, exp.Subquery) else query.left
    if not isinstance(query, exp.Select):
        return {}

    from_clause = query.args.get("from_") or query.args.get("from")
    sources = [from_clause.this] if from_clause is not None else []
    sources.extend(join.this for join in query.args.get("joins") or [])
    src_tables: list[TableSchema | None] = []
    by_alias: dict[str, TableSchema | None] = {}
    for source in sources:
        schema = None
        if isinstance(source, exp.Table) and source.name:
            if cte_sources and not (source.catalog or source.db):
                schema = cte_sources.get(source.name.lower())
            if schema is None:
                schema, _, _ = catalog.resolve_in_context(
                    format_table_ref(source), default_catalog=stmt.default_catalog,
                    default_database=stmt.default_database,
                )
        elif isinstance(source, exp.Subquery):
            cols = _infer_query_columns(source, stmt, catalog, cte_sources)
            schema = TableSchema(
                name=source.alias, columns=_name_query_columns(cols, source.alias_column_names),
            )
        src_tables.append(schema)
        by_alias[source.alias_or_name.lower()] = schema

    columns: dict[str, ColumnInfo] = {}
    for proj in query.expressions:
        if proj.is_star:
            star_sources = [by_alias.get(proj.table.lower())] if isinstance(proj, exp.Column) else src_tables
            if not star_sources or any(s is None or not s.columns for s in star_sources):
                return {}  # An incomplete star expansion would report valid downstream columns as unknown.
            for schema in star_sources:
                assert schema is not None
                for name, column in schema.columns.items():
                    if name not in columns:
                        columns[name] = replace(column)
            continue

        col_name = proj.alias or (proj.name if isinstance(proj, exp.Column) else proj.alias_or_name)
        if not col_name:
            continue
        inner = proj.this if isinstance(proj, exp.Alias) else proj
        inferred_type = "UNKNOWN"
        inferred_family = None
        if isinstance(inner, exp.Column) and inner.name:
            candidates = [by_alias.get(inner.table.lower())] if inner.table else src_tables
            matches = [col for s in candidates if s is not None and (col := s.get_column(inner.name))]
            if len(matches) == 1:
                inferred_type = matches[0].data_type
                inferred_family = matches[0].normalized_type
        elif isinstance(inner, exp.Cast) and inner.to is not None:
            inferred_type = inner.to.sql()
        elif isinstance(inner, exp.Count):
            inferred_type = "BIGINT"

        columns[col_name] = ColumnInfo(
            name=col_name, data_type=inferred_type,
            normalized_type=inferred_family or normalize_type_family(inferred_type),
        )

    return columns


def _like_source(stmt: ParsedStatement) -> exp.Table | None:
    expr = stmt.expression
    if isinstance(expr, exp.Create) and (props := expr.args.get("properties")):
        for prop in props.expressions:
            if isinstance(prop, exp.LikeProperty) and isinstance(prop.this, exp.Table):
                return prop.this
    return None


def _inherit_table_layout(target: TableSchema, source: TableSchema) -> None:
    target.columns = {name: replace(col) for name, col in source.columns.items()}
    target.partition_columns = list(source.partition_columns)
    target.key_columns = list(source.key_columns)
    target.bucket_columns = list(source.bucket_columns)
    target.bucket_count = source.bucket_count
    target.engine = source.engine
    target.table_model = source.table_model


def _schema_signature(schema: TableSchema) -> tuple[Any, ...]:
    return (
        tuple(
            (k.lower(), _canonical_data_type(v.data_type), v.nullable)
            for k, v in schema.columns.items()
        ),
        schema.table_model, tuple(c.lower() for c in schema.key_columns),
        tuple(c.lower() for c in schema.partition_columns),
        tuple(c.lower() for c in schema.bucket_columns),
    )


def _canonical_data_type(data_type: str) -> str:
    return re.sub(r"\s+", "", data_type.upper())


def _format_conflict_reason(
    table_name: str, branch_only: list[str], primary_only: list[str],
    type_diffs: dict[str, dict[str, str]],
) -> str:
    details: list[str] = []
    if branch_only:
        details.append(f"branch-only columns: [{', '.join(branch_only)}]")
    if primary_only:
        details.append(f"primary-only columns: [{', '.join(primary_only)}]")
    if type_diffs:
        formatted = ", ".join(
            f"{col} ({diff['primary']} vs {diff['branch']})"
            for col, diff in sorted(type_diffs.items())
        )
        details.append(f"type diffs: {formatted}")
    if not details:
        details.append("column definitions or table layout differ")
    return (
        f"Conditional Jinja DDL defines divergent schemas for `{table_name}` "
        f"across branches ({'; '.join(details)}); catalog uses primary branch schema."
    )


def _record_schema_conflict(
    catalog: Catalog, stmt: ParsedStatement, primary_schema: TableSchema,
    branch_schema: TableSchema | None = None,
) -> None:
    table_name = primary_schema.full_name
    if branch_schema is None:
        for existing in catalog.schema_conflicts:
            if (
                existing.get("rule_id") == "TEMPLATE"
                and existing.get("file_path") == stmt.file_path
                and str(existing.get("table", "")).lower() == table_name.lower()
            ):
                return
        catalog.schema_conflicts.append(
            {
                "rule_id": "TEMPLATE", "file_path": stmt.file_path, "line": stmt.start_line,
                "table": table_name, "branch_only_columns": [], "primary_only_columns": [],
                "reason": (
                    f"Conditional Jinja ALTER TABLE mutates `{table_name}` inside a non-primary branch; "
                    "catalog uses primary branch schema."
                ),
            }
        )
        return

    primary_cols = {k.lower(): (k, v) for k, v in primary_schema.columns.items()}
    branch_cols = {k.lower(): (k, v) for k, v in branch_schema.columns.items()}
    branch_only = sorted(branch_cols[k][0] for k in branch_cols if k not in primary_cols)
    primary_only = sorted(primary_cols[k][0] for k in primary_cols if k not in branch_cols)
    type_diffs = {
        primary_cols[k][0]: {
            "primary": primary_cols[k][1].data_type, "branch": branch_cols[k][1].data_type,
        }
        for k in sorted(primary_cols.keys() & branch_cols.keys())
        if _canonical_data_type(primary_cols[k][1].data_type)
        != _canonical_data_type(branch_cols[k][1].data_type)
    }

    for existing in catalog.schema_conflicts:
        if (
            existing.get("rule_id") == "TEMPLATE"
            and existing.get("file_path") == stmt.file_path
            and str(existing.get("table", "")).lower() == table_name.lower()
        ):
            merged_branch = sorted(set(existing.get("branch_only_columns", [])) | set(branch_only))
            merged_primary = sorted(
                set(existing.get("primary_only_columns", [])) | set(primary_only)
            )
            merged_types = {**existing.get("type_diffs", {}), **type_diffs}
            existing["branch_only_columns"] = merged_branch
            existing["primary_only_columns"] = merged_primary
            if merged_types:
                existing["type_diffs"] = merged_types
            existing["reason"] = _format_conflict_reason(
                table_name, merged_branch, merged_primary, merged_types
            )
            return

    entry: dict[str, Any] = {
        "rule_id": "TEMPLATE", "file_path": stmt.file_path, "line": stmt.start_line,
        "table": table_name, "branch_only_columns": branch_only,
        "primary_only_columns": primary_only,
        "reason": _format_conflict_reason(table_name, branch_only, primary_only, type_diffs),
    }
    if type_diffs:
        entry["type_diffs"] = type_diffs
    catalog.schema_conflicts.append(entry)


def build_catalog(statements: list[ParsedStatement]) -> Catalog:
    """Register base DDL, apply alters, then resolve schemas that depend on other tables."""
    catalog = Catalog()
    non_create_stmts: list[ParsedStatement] = []
    branch_non_create_stmts: list[ParsedStatement] = []
    like_stmts: dict[str, tuple[ParsedStatement, exp.Table, TableSchema]] = {}

    def register(stmt: ParsedStatement, schema: TableSchema) -> None:
        target = schema.clone()
        key = target.full_name.lower()
        catalog.add(target)
        if source := _like_source(stmt):
            like_stmts[key] = stmt, source, target
        else:
            like_stmts.pop(key, None)

    for stmt in statements:
        if stmt.is_branch_variant:
            continue
        schema = parse_table_ddl(stmt)
        if schema is not None:
            previous = catalog.tables.get(schema.full_name.lower())
            if previous is not None:
                same_file = previous.source_file == schema.source_file
                source_files = (
                    [schema.source_file]
                    if same_file
                    else [previous.source_file, schema.source_file]
                )
                reason = (
                    f"Duplicate CREATE TABLE for `{schema.full_name}` in `{schema.source_file}` "
                    f"(lines {previous.start_line} and {schema.start_line}). "
                    f"The catalog uses the later definition at line {schema.start_line}."
                    if same_file
                    else (
                        f"Duplicate CREATE TABLE for `{schema.full_name}` in "
                        f"`{previous.source_file}` and `{schema.source_file}`. "
                        f"The catalog uses the later definition at `{schema.source_file}:{schema.start_line}`."
                    )
                )
                catalog.schema_conflicts.append(
                    {
                        "rule_id": "CATALOG", "file_path": schema.source_file,
                        "line": schema.start_line, "table": schema.full_name,
                        "source_files": source_files, "reason": reason,
                    }
                )
            register(stmt, schema)
        else:
            non_create_stmts.append(stmt)

    for stmt in statements:
        if not stmt.is_branch_variant:
            continue
        schema = parse_table_ddl(stmt)
        if schema is not None:
            key = schema.full_name.lower()
            if key not in catalog.tables:
                register(stmt, schema)
            else:
                existing = catalog.tables[key]
                if _schema_signature(schema) != _schema_signature(existing):
                    _record_schema_conflict(catalog, stmt, existing, schema)
        else:
            branch_non_create_stmts.append(stmt)

    alter_stmts: list[tuple[ParsedStatement, re.Match[str]]] = []
    branch_alters: list[tuple[ParsedStatement, re.Match[str]]] = []
    query_stmts: dict[str, tuple[ParsedStatement, exp.Create, TableSchema]] = {}
    for stmt in chain(non_create_stmts, branch_non_create_stmts):
        if match := _match_alter_table(stmt):
            alters = branch_alters if stmt.is_branch_variant else alter_stmts
            alters.append((stmt, match))
        elif (
            isinstance(expr := stmt.expression, exp.Create)
            and (expr.kind or "").upper() in {"TABLE", "VIEW"}
            and isinstance(expr.expression, exp.Query)
            and (schema := _query_ddl_schema(stmt, expr)) is not None
        ):
            key = schema.full_name.lower()
            if previous := query_stmts.get(key):
                if not (
                    schema.table_model == previous[2].table_model == "VIEW"
                    and expr.args.get("replace") and not stmt.is_branch_variant
                ):
                    continue
            elif key in catalog.tables:
                continue
            elif schema.table_model != "VIEW":
                table = expr.this.this if isinstance(expr.this, exp.Schema) else expr.this
                if catalog.resolve_in_context(
                    format_table_ref(table), default_catalog=stmt.default_catalog,
                    default_database=stmt.default_database,
                )[1] != "missing":
                    continue
            query_stmts[key] = stmt, expr, schema
            if schema.table_model == "VIEW":
                catalog.add(schema)

    like_targets = set(like_stmts)
    deferred_alters = [
        (stmt, match)
        for stmt, match in alter_stmts
        if not _apply_alter_table(stmt, catalog, match, like_targets)
    ]

    # Revisit inferred projections as upstream schemas become available, including forward references.
    for _ in range(len(like_stmts) + len(query_stmts)):
        changed = False
        for stmt, source_ref, target in like_stmts.values():
            source, _, _ = catalog.resolve_in_context(
                format_table_ref(source_ref), default_catalog=stmt.default_catalog,
                default_database=stmt.default_database,
            )
            if source is not None and source.columns and source.columns != target.columns:
                _inherit_table_layout(target, source)
                changed = True
        for key, (stmt, expr, schema) in query_stmts.items():
            columns = _infer_query_columns(expr.expression, stmt, catalog)
            if isinstance(expr.this, exp.Schema):
                columns = _name_query_columns(columns, [col.name for col in expr.this.expressions])
            if columns != schema.columns:
                schema.columns = columns
                if key not in catalog.tables:
                    catalog.add(schema)
                changed = True
        if not changed:
            break

    for stmt, match in deferred_alters:
        _apply_alter_table(stmt, catalog, match)

    for stmt, match in branch_alters:
        full_ref = ".".join(_split_dotted_name(match.group(1)))
        existing, _, _ = catalog.resolve_in_context(
            full_ref, default_catalog=stmt.default_catalog, default_database=stmt.default_database,
        )
        if existing is not None:
            _record_schema_conflict(catalog, stmt, existing)

    return catalog
