"""Offline metadata catalog builder from Doris, StarRocks, Paimon, and Flink DDL."""

from __future__ import annotations

import re

from sqlglot import exp

from .models import (
    Catalog,
    ColumnInfo,
    ParsedStatement,
    TableSchema,
    normalize_type_family,
)

_CREATE_TABLE_RE = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:EXTERNAL\s+|TEMPORARY\s+)?TABLE\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?([`\w.]+)",
    re.IGNORECASE | re.DOTALL,
)
_MODEL_KEY_RE = re.compile(
    r"\b(DUPLICATE|UNIQUE|AGGREGATE|PRIMARY)\s+KEY\s*\(([^)]*)\)",
    re.IGNORECASE | re.DOTALL,
)
_PARTITION_BY_RE = re.compile(
    r"\bPARTITION(?:ED)?\s+BY\s+(?:(?:RANGE|LIST)\s*)?\(([^)]*)\)",
    re.IGNORECASE | re.DOTALL,
)
_DISTRIBUTED_HASH_RE = re.compile(
    r"\bDISTRIBUTED\s+BY\s+HASH\s*\(([^)]+)\)\s*BUCKETS\s+(AUTO|\d+)",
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


def _extract_balanced_parens(text: str, open_idx: int) -> tuple[str, int]:
    """Extract content inside balanced `(...)` starting at `open_idx`."""
    depth = 0
    in_single = False
    in_double = False
    n = len(text)
    i = open_idx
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
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : i], i
        i += 1
    return text[open_idx + 1 :], n - 1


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
            angle_depth += 1
        elif ch == ">":
            angle_depth = max(0, angle_depth - 1)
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
    constraint_prefixes = ("PRIMARY ", "UNIQUE ", "INDEX ", "KEY ", "CONSTRAINT ", "WATERMARK ", "PERIOD ")

    for item in _split_top_level_commas(body):
        upper = item.lstrip().upper()
        if any(upper.startswith(prefix) for prefix in constraint_prefixes):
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


def parse_table_ddl(stmt: ParsedStatement) -> TableSchema | None:
    """Parse a `CREATE TABLE` statement into a `TableSchema`, or return `None`."""
    header_match = _CREATE_TABLE_RE.match(stmt.sql)
    if not header_match:
        return None

    # Skip CREATE TABLE ... AS SELECT for catalog DDL extraction unless it also defines schema
    if re.search(r"\)\s*AS\s+SELECT\b|\bAS\s+SELECT\b", stmt.sql, re.IGNORECASE) and "(" not in stmt.sql.split("AS", 1)[0]:
        return None

    raw_table = header_match.group(1)
    parts = [_strip_ident(p) for p in raw_table.split(".")]
    database = parts[-2] if len(parts) >= 2 else None
    table_name = parts[-1]

    # Locate column definition block `( ... )` right after table name
    after_header_idx = header_match.end()
    open_paren_idx = stmt.sql.find("(", after_header_idx)
    columns: dict[str, ColumnInfo] = {}
    after_cols_sql = stmt.sql[after_header_idx:]

    if open_paren_idx != -1:
        # Ensure nothing like AS SELECT precedes the first '('
        between = stmt.sql[after_header_idx:open_paren_idx].strip()
        if not between or between.upper().startswith("LIKE"):
            body, close_idx = _extract_balanced_parens(stmt.sql, open_paren_idx)
            columns = _parse_columns_from_body(body)
            after_cols_sql = stmt.sql[close_idx + 1 :]

    if not columns:
        columns = _extract_columns_from_ast(stmt.expression)

    # Properties from both PROPERTIES (...) and WITH (...)
    properties: dict[str, str] = {}
    properties.update(_extract_properties_block(stmt.sql, "WITH"))
    properties.update(_extract_properties_block(stmt.sql, "PROPERTIES"))

    engine = _detect_engine(stmt.sql, properties, stmt.dialect)

    # Table model and key columns
    table_model = "UNKNOWN"
    key_columns: list[str] = []
    model_match = _MODEL_KEY_RE.search(stmt.sql)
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
            _strip_ident(c)
            for c in properties["primary-key"].split(",")
            if _strip_ident(c)
        ]

    # Partition columns
    partition_columns: list[str] = []
    part_match = _PARTITION_BY_RE.search(after_cols_sql) or _PARTITION_BY_RE.search(stmt.sql)
    if part_match:
        part_inner = part_match.group(1).strip()
        if part_inner:
            for item in _split_top_level_commas(part_inner):
                tok = item.strip().split()[0]
                col = _strip_ident(tok)
                if col:
                    partition_columns.append(col)

    # Bucket columns & count (Doris/StarRocks DISTRIBUTED BY, or Paimon WITH)
    bucket_columns: list[str] = []
    bucket_count: int | str | None = None

    dist_hash = _DISTRIBUTED_HASH_RE.search(stmt.sql)
    if dist_hash:
        bucket_columns = [_strip_ident(c) for c in dist_hash.group(1).split(",") if _strip_ident(c)]
        raw_b = dist_hash.group(2).upper()
        bucket_count = "AUTO" if raw_b == "AUTO" else int(raw_b)
    else:
        dist_rand = _DISTRIBUTED_RANDOM_RE.search(stmt.sql)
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
    )


def build_catalog(statements: list[ParsedStatement]) -> Catalog:
    """Build an in-memory `Catalog` from parsed project statements."""
    catalog = Catalog()
    for stmt in statements:
        schema = parse_table_ddl(stmt)
        if schema is not None:
            catalog.add(schema)
    return catalog
