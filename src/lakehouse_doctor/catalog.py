"""Offline metadata catalog builder from Doris, StarRocks, Paimon, and Flink DDL."""

from __future__ import annotations

import re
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
from .sql_scanner import (
    blank_sql_comments,
    extract_balanced_parens_checked,
    has_balanced_parens,
)

_CREATE_TABLE_RE = re.compile(
    r"^\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?|REPLACE\s+)(?:EXTERNAL\s+|TEMPORARY\s+)?TABLE\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?([`\w.$]+)",
    re.IGNORECASE | re.DOTALL,
)
_MODEL_KEY_RE = re.compile(
    r"\b(DUPLICATE|UNIQUE|AGGREGATE|PRIMARY)\s+KEY\s*\(([^)]*)\)",
    re.IGNORECASE | re.DOTALL,
)
_PARTITION_BY_KW_RE = re.compile(r"\bPARTITION(?:ED)?\s+BY\b", re.IGNORECASE)
_PARTITION_RANGE_LIST_RE = re.compile(r"^\s*(?:RANGE|LIST)\b\s*", re.IGNORECASE)
_PARTITION_DATE_TRUNC_RE = re.compile(r"^\s*DATE_TRUNC\b\s*", re.IGNORECASE)
_IDENT_RE = re.compile(r"^[`\w.]+$")
_GENERIC_TYPE_BEFORE_ANGLE_RE = re.compile(
    r"\b(?:ARRAY|MAP|STRUCT|ROW|MULTISET|LIST)\s*$",
    re.IGNORECASE,
)
_DISTRIBUTED_HASH_RE = re.compile(
    r"\bDISTRIBUTED\s+BY\s+HASH\s*\(([^)]+)\)(?:\s*BUCKETS\s+(AUTO|\d+))?",
    re.IGNORECASE | re.DOTALL,
)
_DISTRIBUTED_RANDOM_RE = re.compile(
    r"\bDISTRIBUTED\s+BY\s+RANDOM\s*BUCKETS\s+(AUTO|\d+)",
    re.IGNORECASE | re.DOTALL,
)
_KV_PAIR_RE = re.compile(
    r"""['"]([^'"]+)['"]\s*=\s*['"]([^'"]*)['"]""",
    re.DOTALL,
)
_TABLE_COMMENT_RE = re.compile(
    r"\bCOMMENT\s*=?\s*(['\"])((?:\\.|(?!\1).)*)\1",
    re.IGNORECASE | re.DOTALL,
)
_COL_COMMENT_RE = re.compile(
    r"\bCOMMENT\s+(['\"])((?:\\.|(?!\1).)*)\1",
    re.IGNORECASE | re.DOTALL,
)


def _strip_ident(name: str) -> str:
    return name.strip("`\"' ")


def _split_dotted_name(raw: str) -> list[str]:
    """Split a possibly backtick-quoted dotted name (`db`.`tbl`) into unquoted parts."""
    return [_strip_ident(part) for part in raw.split(".")]


def _blank_sql_comments(text: str) -> str:
    """Replace `--`, `#`, and `/* */` comments with spaces, preserving length and newlines."""
    return blank_sql_comments(text, keep_hints=False)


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
        inner, _ = _extract_balanced_parens(expr_text, func.end() - 1)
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

    inner, _ = _extract_balanced_parens(rest, rest.index("("))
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


def _extract_balanced_parens_checked(text: str, open_idx: int) -> tuple[str, int, bool]:
    """Extract content inside `(...)` starting at `open_idx`; return `(inner, close_idx, closed_ok)`."""
    return extract_balanced_parens_checked(text, open_idx)


def _extract_balanced_parens(text: str, open_idx: int) -> tuple[str, int]:
    """Extract content inside balanced `(...)` starting at `open_idx`."""
    inner, close_idx, _ = extract_balanced_parens_checked(text, open_idx)
    return inner, close_idx


def _has_balanced_parens(text: str) -> bool:
    """Return True if all parentheses in `text` (outside quotes and comments) are balanced."""
    return has_balanced_parens(text)


def _split_top_level_commas(text: str) -> list[str]:
    """Split a comma-separated DDL body respecting parentheses, angle brackets, and quotes."""
    parts: list[str] = []
    paren_depth = 0
    angle_depth = 0
    in_single = False
    in_double = False
    start = 0
    n = len(text)
    i = 0

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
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
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth = max(0, paren_depth - 1)
        elif ch == "<":
            if _GENERIC_TYPE_BEFORE_ANGLE_RE.search(text[:i]):
                angle_depth += 1
        elif ch == ">":
            if angle_depth > 0:
                angle_depth -= 1
        elif ch == "," and paren_depth == 0 and angle_depth == 0:
            chunk = text[start:i].strip()
            if chunk:
                parts.append(chunk)
            start = i + 1
        i += 1

    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_columns_from_body(body: str) -> dict[str, ColumnInfo]:
    """Parse columns from inside `CREATE TABLE (...)` using balanced splitting."""
    columns: dict[str, ColumnInfo] = {}
    # Table-level constraints only: a column literally named `key` / `index` must stay a column
    # (`key VARCHAR(10)` is a column, `KEY idx_name (col)` is an index definition).
    constraint_re = re.compile(
        r"^\s*(?:PRIMARY|UNIQUE|CONSTRAINT|FOREIGN|CHECK|WATERMARK|PERIOD)\b|^\s*(?:KEY|INDEX)\s+(?:\w+\s+)?\(",
        re.IGNORECASE,
    )

    for item in _split_top_level_commas(body):
        if constraint_re.match(item):
            continue

        # Extract column name and remainder
        col_match = re.match(r"^\s*(`[^`]+`|\"[^\"]+\"|\w+)\s+(.+)$", item, re.DOTALL)
        if not col_match:
            continue

        col_name = _strip_ident(col_match.group(1))
        rest = col_match.group(2).strip()

        comment_match = _COL_COMMENT_RE.search(rest)
        comment = comment_match.group(2) if comment_match else None
        nullable = "NOT NULL" not in rest.upper()

        # Extract data type (e.g., DECIMAL(18, 2), ARRAY<STRING>, VARCHAR(64), BIGINT)
        type_match = re.match(
            r"^([A-Za-z_]\w*(?:\s*\([^)]*\)|\s*<[^>]*>)?)",
            rest,
            re.DOTALL,
        )
        raw_type = type_match.group(1).strip() if type_match else rest.split()[0]
        raw_type = re.sub(r"\s+", " ", raw_type)
        if raw_type.upper() == "AS":
            raw_type = "COMPUTED"

        columns[col_name] = ColumnInfo(
            name=col_name,
            data_type=raw_type,
            normalized_type=normalize_type_family(raw_type),
            comment=comment,
            nullable=nullable,
        )

    return columns


def _extract_properties_block(sql: str, keyword: str) -> dict[str, str]:
    """Extract key/value pairs from `PROPERTIES (...)` or `WITH (...)`."""
    props: dict[str, str] = {}
    pattern = re.compile(rf"\b{keyword}\s*\(", re.IGNORECASE)
    for match in pattern.finditer(sql):
        open_idx = match.end() - 1
        block, _ = _extract_balanced_parens(sql, open_idx)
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
            name=col_name,
            data_type=raw_type,
            normalized_type=normalize_type_family(raw_type),
            comment=comment,
            nullable=nullable,
        )
    return columns


def _strip_parenthesized_blocks(text: str) -> str:
    """Replace top-level `(...)` blocks with spaces so table-option COMMENT scans stay exact."""
    parts: list[str] = []
    i = 0
    n = len(text)
    in_single = False
    in_double = False

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_single:
            parts.append(ch)
            if ch == "\\" and nxt:
                parts.append(nxt)
                i += 2
                continue
            if ch == "'" and nxt == "'":
                parts.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            parts.append(ch)
            if ch == "\\" and nxt:
                parts.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            parts.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            parts.append(ch)
            i += 1
            continue
        if ch == "(":
            _, close_idx = _extract_balanced_parens(text, i)
            parts.append(" ")
            i = close_idx + 1
            continue
        parts.append(ch)
        i += 1
    return "".join(parts)


def _extract_table_comment(after_cols_sql: str) -> str | None:
    stripped = _strip_parenthesized_blocks(after_cols_sql)
    match = _TABLE_COMMENT_RE.search(stripped)
    return match.group(2) if match else None


def _ddl_source_sql(stmt: ParsedStatement) -> str:
    return stmt.sanitized_sql if stmt.sanitized_sql is not None else stmt.sql


def parse_table_ddl(stmt: ParsedStatement) -> TableSchema | None:
    """Parse a `CREATE TABLE` (or Spark `REPLACE TABLE`) statement into a `TableSchema`, or return `None`."""
    src_sql = _ddl_source_sql(stmt)
    if stmt._ddl_cache_sql == src_sql:
        return stmt._ddl_cache_val
    result = _parse_table_ddl_impl(stmt, src_sql)
    stmt._ddl_cache_sql = src_sql
    stmt._ddl_cache_val = result
    return result


def _parse_table_ddl_impl(stmt: ParsedStatement, src_sql: str) -> TableSchema | None:
    if stmt.parse_error:
        return None
    # Comments are blanked (same length) so `IF NOT EXISTS /* c */ t` and column lists with
    # `-- a, b, c` comments are parsed from their code tokens only.
    clean = _blank_sql_comments(src_sql)
    header_match = _CREATE_TABLE_RE.match(clean)
    if not header_match:
        return None

    # Skip CREATE TABLE ... AS SELECT for catalog DDL extraction unless it also defines schema
    if (
        re.search(r"\)\s*AS\s+SELECT\b|\bAS\s+SELECT\b", clean, re.IGNORECASE)
        and "(" not in clean.split("AS", 1)[0]
    ):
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
    open_paren_idx = clean.find("(", after_header_idx)
    columns: dict[str, ColumnInfo] = {}
    after_cols_sql = clean[after_header_idx:]

    if open_paren_idx != -1:
        # Ensure nothing like AS SELECT precedes the first '('
        between = clean[after_header_idx:open_paren_idx].strip()
        if not between or between.upper().startswith("LIKE"):
            body, close_idx, closed_ok = _extract_balanced_parens_checked(clean, open_paren_idx)
            if not closed_ok:
                return None
            columns = _parse_columns_from_body(body)
            after_cols_sql = clean[close_idx + 1 :]

    if not columns:
        columns = _extract_columns_from_ast(stmt.expression)

    if (
        not columns
        and stmt.expression is None
        and not re.search(r"\bLIKE\b", clean[after_header_idx:], re.IGNORECASE)
    ):
        return None

    # Properties from both PROPERTIES (...) and WITH (...)
    properties: dict[str, str] = {}
    properties.update(_extract_properties_block(clean, "WITH"))
    properties.update(_extract_properties_block(clean, "PROPERTIES"))

    engine = _detect_engine(clean, properties, stmt.dialect)

    # Table model and key columns
    table_model = "UNKNOWN"
    key_columns: list[str] = []
    model_match = _MODEL_KEY_RE.search(clean)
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
    partition_spec = _partition_spec(after_cols_sql) or _partition_spec(clean)
    partition_columns = [col for col, _ in partition_spec if col]

    # Hive/MaxCompute/Spark declare partition columns with a type outside the column list
    existing = {c.lower() for c in columns}
    for col, declared_type in partition_spec:
        if declared_type and col and col.lower() not in existing:
            columns[col] = ColumnInfo(
                name=col,
                data_type=declared_type,
                normalized_type=normalize_type_family(declared_type),
            )
            existing.add(col.lower())

    # Bucket columns & count (Doris/StarRocks DISTRIBUTED BY, or Paimon WITH)
    bucket_columns: list[str] = []
    bucket_count: int | str | None = None

    dist_hash = _DISTRIBUTED_HASH_RE.search(clean)
    if dist_hash:
        bucket_columns = [_strip_ident(c) for c in dist_hash.group(1).split(",") if _strip_ident(c)]
        raw_b = dist_hash.group(2).upper() if dist_hash.group(2) else "AUTO"
        bucket_count = "AUTO" if raw_b == "AUTO" else int(raw_b)
    else:
        dist_rand = _DISTRIBUTED_RANDOM_RE.search(clean)
        if dist_rand:
            raw_b = dist_rand.group(1).upper()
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
    table_comment = _extract_table_comment(after_cols_sql)

    return TableSchema(
        name=table_name,
        database=database,
        engine=engine,
        table_model=table_model,
        columns=columns,
        key_columns=key_columns,
        partition_columns=partition_columns,
        bucket_columns=bucket_columns,
        bucket_count=bucket_count,
        properties=properties,
        comment=table_comment,
        source_file=stmt.file_path,
        start_line=stmt.start_line,
        raw_sql=stmt.sql,
        catalog_name=catalog_name,
    )


def is_create_table_statement(stmt: ParsedStatement) -> bool:
    """True for a validated column DDL, including those with template table names."""
    if stmt.parse_error:
        return False
    clean = _blank_sql_comments(_ddl_source_sql(stmt))
    header_match = _CREATE_TABLE_RE.match(clean)
    if not header_match:
        return False
    open_idx = clean.find("(", header_match.end())
    if open_idx == -1:
        return False
    between = clean[header_match.end() : open_idx].strip()
    if between and not between.upper().startswith("LIKE"):
        return False
    if not _has_balanced_parens(clean):
        return False
    body, _, closed_ok = _extract_balanced_parens_checked(clean, open_idx)
    return closed_ok and bool(_parse_columns_from_body(body))


_ALTER_TABLE_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?([`\w.]+)\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_ALTER_ADD_PARENS_RE = re.compile(
    r"^\s*ADD\s+(?:COLUMNS?\s+)?(?:IF\s+NOT\s+EXISTS\s+)?\(",
    re.IGNORECASE,
)
_ALTER_ADD_SINGLE_RE = re.compile(
    r"^\s*ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_ALTER_DROP_COL_RE = re.compile(
    r"^\s*DROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?(`[^`]+`|\"[^\"]+\"|\w+)\s*$",
    re.IGNORECASE,
)
_ALTER_RENAME_COL_RE = re.compile(
    r"^\s*RENAME\s+COLUMN\s+(`[^`]+`|\"[^\"]+\"|\w+)\s+(?:TO\s+)?(`[^`]+`|\"[^\"]+\"|\w+)\s*$",
    re.IGNORECASE,
)
_ALTER_MODIFY_COL_RE = re.compile(
    r"^\s*MODIFY\s+(?:COLUMN\s+)?(.+)$",
    re.IGNORECASE | re.DOTALL,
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


def apply_alter_table(stmt: ParsedStatement, catalog: Catalog) -> bool:
    """Apply `ALTER TABLE ADD/DROP/RENAME/MODIFY COLUMN` mutations to an existing `Catalog` table."""
    clean = _blank_sql_comments(_ddl_source_sql(stmt)).rstrip()
    if clean.endswith(";"):
        clean = clean[:-1].rstrip()
    match = _ALTER_TABLE_RE.match(clean)
    if not match:
        return False

    parts = _split_dotted_name(match.group(1))
    full_ref = ".".join(parts)
    schema, _, _ = catalog.resolve_in_context(
        full_ref,
        default_catalog=stmt.default_catalog,
        default_database=stmt.default_database,
    )
    if schema is None:
        return False

    changed = False
    for action in _split_top_level_commas(match.group(2)):
        item = action.strip()
        if not item:
            continue

        add_parens = _ALTER_ADD_PARENS_RE.match(item)
        if add_parens:
            inner, _ = _extract_balanced_parens(item, add_parens.end() - 1)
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
                    name=new_name,
                    data_type=old_info.data_type,
                    normalized_type=old_info.normalized_type,
                    comment=old_info.comment,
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
                        name=old_info.name,
                        data_type=col_info.data_type,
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


def _infer_ctas_schema(stmt: ParsedStatement, catalog: Catalog) -> TableSchema | None:
    """Infer a `TableSchema` for `CREATE TABLE tgt AS SELECT ...` when `tgt` is not yet registered."""
    expr = stmt.expression
    if not isinstance(expr, exp.Create) or (expr.kind or "").upper() != "TABLE":
        return None
    query = expr.expression
    while isinstance(query, (exp.Subquery, exp.Union)):
        query = query.this if isinstance(query, exp.Subquery) else query.left
    if not isinstance(query, exp.Select):
        return None

    tbl_node = expr.this.this if isinstance(expr.this, exp.Schema) else expr.this
    if not isinstance(tbl_node, exp.Table) or not tbl_node.name:
        return None

    full_ref = format_table_ref(tbl_node)
    if (
        catalog.resolve_in_context(
            full_ref, default_catalog=stmt.default_catalog, default_database=stmt.default_database
        )[1]
        != "missing"
    ):
        return None

    src_tables: dict[str, TableSchema] = {}
    from_clause = query.args.get("from_") or query.args.get("from")
    tbl_nodes: list[exp.Table] = []
    if from_clause is not None and isinstance(from_clause.this, exp.Table):
        tbl_nodes.append(from_clause.this)
    for join in query.args.get("joins") or []:
        if isinstance(join.this, exp.Table):
            tbl_nodes.append(join.this)
    for t in tbl_nodes:
        if not t.name:
            continue
        s, _, _ = catalog.resolve_in_context(
            format_table_ref(t),
            default_catalog=stmt.default_catalog,
            default_database=stmt.default_database,
        )
        if s is not None:
            alias = (t.alias or t.name).lower()
            src_tables[alias] = s
            src_tables.setdefault(t.name.lower(), s)

    columns: dict[str, ColumnInfo] = {}
    for proj in query.expressions:
        if isinstance(proj, exp.Star):
            for s in src_tables.values():
                for cname, cinfo in s.columns.items():
                    columns.setdefault(cname, cinfo)
            continue
        if isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star):
            qual = proj.table.lower() if proj.table else ""
            s = src_tables.get(qual)
            if s is not None:
                for cname, cinfo in s.columns.items():
                    columns.setdefault(cname, cinfo)
            continue

        col_name = proj.alias or (proj.name if isinstance(proj, exp.Column) else proj.alias_or_name)
        if not col_name:
            continue
        inner = proj.this if isinstance(proj, exp.Alias) else proj
        inferred_type = "UNKNOWN"
        if isinstance(inner, exp.Column) and inner.name:
            qual = inner.table.lower() if inner.table else ""
            target_s = (
                src_tables.get(qual)
                if qual
                else (next(iter(src_tables.values())) if len(src_tables) == 1 else None)
            )
            if target_s is not None:
                cinfo = target_s.get_column(inner.name)
                if cinfo is not None:
                    inferred_type = cinfo.data_type
        elif isinstance(inner, exp.Cast) and inner.to is not None:
            inferred_type = inner.to.sql()
        elif isinstance(inner, exp.Count):
            inferred_type = "BIGINT"

        columns[col_name] = ColumnInfo(
            name=col_name,
            data_type=inferred_type,
            normalized_type=normalize_type_family(inferred_type),
        )

    if not columns:
        return None

    return TableSchema(
        name=tbl_node.name,
        catalog_name=tbl_node.catalog or stmt.default_catalog,
        database=tbl_node.db or stmt.default_database,
        engine=stmt.dialect or "generic",
        table_model="UNKNOWN",
        columns=columns,
        source_file=stmt.file_path,
        start_line=stmt.start_line,
        raw_sql=stmt.sql,
    )


def _schema_signature(schema: TableSchema) -> tuple[Any, ...]:
    return (
        tuple(
            (k.lower(), _canonical_data_type(v.data_type), v.nullable)
            for k, v in schema.columns.items()
        ),
        schema.table_model,
        tuple(c.lower() for c in schema.key_columns),
        tuple(c.lower() for c in schema.partition_columns),
        tuple(c.lower() for c in schema.bucket_columns),
    )


def _canonical_data_type(data_type: str) -> str:
    return re.sub(r"\s+", "", data_type.upper())


def _format_conflict_reason(
    table_name: str,
    branch_only: list[str],
    primary_only: list[str],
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
    catalog: Catalog,
    stmt: ParsedStatement,
    primary_schema: TableSchema,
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
                "rule_id": "TEMPLATE",
                "file_path": stmt.file_path,
                "line": stmt.start_line,
                "table": table_name,
                "branch_only_columns": [],
                "primary_only_columns": [],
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
            "primary": primary_cols[k][1].data_type,
            "branch": branch_cols[k][1].data_type,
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
        "rule_id": "TEMPLATE",
        "file_path": stmt.file_path,
        "line": stmt.start_line,
        "table": table_name,
        "branch_only_columns": branch_only,
        "primary_only_columns": primary_only,
        "reason": _format_conflict_reason(table_name, branch_only, primary_only, type_diffs),
    }
    if type_diffs:
        entry["type_diffs"] = type_diffs
    catalog.schema_conflicts.append(entry)


def build_catalog(statements: list[ParsedStatement]) -> Catalog:
    """Build an in-memory `Catalog` cleanly (`CREATE` -> `ALTER` -> `CTAS` -> deferred `ALTER`)."""
    catalog = Catalog()
    non_create_stmts: list[ParsedStatement] = []
    branch_non_create_stmts: list[ParsedStatement] = []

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
                        "rule_id": "CATALOG",
                        "file_path": schema.source_file,
                        "line": schema.start_line,
                        "table": schema.full_name,
                        "source_files": source_files,
                        "reason": reason,
                    }
                )
            catalog.add(schema.clone())
        else:
            non_create_stmts.append(stmt)

    for stmt in statements:
        if not stmt.is_branch_variant:
            continue
        schema = parse_table_ddl(stmt)
        if schema is not None:
            key = schema.full_name.lower()
            if key not in catalog.tables:
                catalog.add(schema.clone())
            else:
                existing = catalog.tables[key]
                if _schema_signature(schema) != _schema_signature(existing):
                    _record_schema_conflict(catalog, stmt, existing, schema)
        else:
            branch_non_create_stmts.append(stmt)

    deferred_alters: list[ParsedStatement] = []
    for stmt in non_create_stmts:
        if not apply_alter_table(stmt, catalog):
            deferred_alters.append(stmt)

    # Infer CTAS table schemas to fixpoint so chained CTAS see upstream & altered columns
    ctas_candidates = [*deferred_alters, *branch_non_create_stmts]
    for _ in range(max(len(ctas_candidates) + 1, 8)):
        added_any = False
        for stmt in ctas_candidates:
            ctas_schema = _infer_ctas_schema(stmt, catalog)
            if ctas_schema is not None:
                catalog.add(ctas_schema)
                added_any = True
        if not added_any:
            break

    for stmt in deferred_alters:
        apply_alter_table(stmt, catalog)

    for stmt in branch_non_create_stmts:
        clean = _blank_sql_comments(_ddl_source_sql(stmt)).rstrip()
        if clean.endswith(";"):
            clean = clean[:-1].rstrip()
        match = _ALTER_TABLE_RE.match(clean)
        if match:
            full_ref = ".".join(_split_dotted_name(match.group(1)))
            existing, _, _ = catalog.resolve_in_context(
                full_ref,
                default_catalog=stmt.default_catalog,
                default_database=stmt.default_database,
            )
            if existing is not None:
                _record_schema_conflict(catalog, stmt, existing)

    return catalog
