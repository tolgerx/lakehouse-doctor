"""SQL scheduler template preprocessor preserving exact line numbers."""

from __future__ import annotations

import re

from .sql_scanner import extract_balanced_parens_checked, iter_sql_segments

_REF_RE = re.compile(
    r"^\s*ref\s*\((?:[^,)]*,\s*)?['\"]([^'\"]+)['\"]\s*\)\s*$",
    re.IGNORECASE,
)
_SOURCE_RE = re.compile(
    r"^\s*source\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)\s*$",
    re.IGNORECASE,
)
_TABLE_KW_BEFORE_RE = re.compile(
    r"\b(?:FROM|JOIN|INTO|TABLE|UPDATE|VIEW|CATALOG|DATABASE)\s+$",
    re.IGNORECASE,
)
_LIMIT_KW_BEFORE_RE = re.compile(
    r"\b(?:LIMIT|OFFSET)\s+$",
    re.IGNORECASE,
)
_QUOTED_VAR_SCAN_RE = re.compile(
    r"(?:\$\{([^}]+)\}|\#\{([^}]+)\}|\{\{\s*([^{}]+?)\s*\}\})"
)
_BARE_VAR_RE = re.compile(r"\$[A-Za-z_]\w*")


def _preserve_newlines(raw: str, replacement: str) -> str:
    nl_count = raw.count("\n")
    return replacement + ("\n" * nl_count)


def _previous_code_context(out_parts: list[str]) -> str:
    tail = "".join(out_parts[-12:])
    if len(tail) > 64:
        tail = tail[-64:]
    return tail


def preprocess_sql_templates_detailed(content: str) -> tuple[str, list[str], list[int]]:
    """Sanitize scheduler & Jinja macros while tracking dropped conditional branch lines.

    Returns `(sanitized_sql, sorted_unique_variables, sorted_dropped_branch_lines)`.
    """
    if (
        "$" not in content
        and "{{" not in content
        and "{%" not in content
        and "{#" not in content
        and "#{" not in content
    ):
        return content, [], []

    n = len(content)
    i = 0
    out: list[str] = []
    vars_found: set[str] = set()
    dropped_branch_lines: list[int] = []

    in_single = False
    in_double = False
    in_backtick = False
    in_dollar = False
    in_line_comment = False
    in_block_comment = False
    if_stack: list[bool] = []

    while i < n:
        ch = content[i]
        nxt = content[i + 1] if i + 1 < n else ""

        if any(if_stack):
            if content.startswith("{%", i):
                end = content.find("%}", i + 2)
                if end != -1:
                    raw = content[i : end + 2]
                    tag_kw_m = re.match(r"^\s*(if|elif|else|endif)\b", content[i + 2 : end], re.IGNORECASE)
                    if tag_kw_m:
                        kw = tag_kw_m.group(1).lower()
                        if kw == "if":
                            if_stack.append(True)
                        elif kw in {"elif", "else"} and if_stack:
                            if not any(if_stack[:-1]):
                                dropped_branch_lines.append(content.count("\n", 0, i) + 1)
                        elif kw == "endif" and if_stack:
                            if_stack.pop()
                    out.append(_preserve_newlines(raw, " "))
                    i = end + 2
                    continue
            if ch == "\n":
                out.append("\n")
            i += 1
            continue

        if in_line_comment:
            out.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if in_block_comment:
            out.append(ch)
            if ch == "*" and nxt == "/":
                out.append(nxt)
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue

        if in_single:
            out.append(ch)
            if ch == "\\" and nxt:
                out.append(nxt)
                i += 2
                continue
            if ch == "'" and nxt == "'":
                out.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue

        if in_double:
            out.append(ch)
            if ch == "\\" and nxt:
                out.append(nxt)
                i += 2
                continue
            if ch == '"' and nxt == '"':
                out.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue

        if in_backtick:
            out.append(ch)
            if ch == "`":
                in_backtick = False
            i += 1
            continue

        if in_dollar:
            out.append(ch)
            if ch == "$" and nxt == "$":
                out.append(nxt)
                in_dollar = False
                i += 2
                continue
            i += 1
            continue

        # Comment and quote openers
        if ch == "-" and nxt == "-":
            in_line_comment = True
            out.append("--")
            i += 2
            continue
        if ch == "#" and nxt != "{":
            in_line_comment = True
            out.append("#")
            i += 1
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            out.append("/*")
            i += 2
            continue
        if ch == "$" and nxt == "$":
            in_dollar = True
            out.append("$$")
            i += 2
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
            i += 1
            continue
        if ch == "`":
            in_backtick = True
            out.append(ch)
            i += 1
            continue

        # Jinja comment {# ... #}
        if content.startswith("{#", i):
            end = content.find("#}", i + 2)
            if end != -1:
                raw = content[i : end + 2]
                out.append(_preserve_newlines(raw, " "))
                i = end + 2
                continue

        # Jinja statement {% ... %}
        if content.startswith("{%", i):
            end = content.find("%}", i + 2)
            if end != -1:
                raw = content[i : end + 2]
                tag_kw_m = re.match(r"^\s*(if|elif|else|endif)\b", content[i + 2 : end], re.IGNORECASE)
                if tag_kw_m:
                    kw = tag_kw_m.group(1).lower()
                    if kw == "if":
                        if_stack.append(False)
                    elif kw in {"elif", "else"} and if_stack:
                        if_stack[-1] = True
                        dropped_branch_lines.append(content.count("\n", 0, i) + 1)
                    elif kw == "endif" and if_stack:
                        if_stack.pop()
                out.append(_preserve_newlines(raw, " "))
                i = end + 2
                continue

        # Jinja expression {{ ... }}
        if content.startswith("{{", i):
            end = content.find("}}", i + 2)
            if end != -1:
                raw = content[i : end + 2]
                inner = content[i + 2 : end].strip()
                vars_found.add(inner)

                ref_m = _REF_RE.match(inner)
                src_m = _SOURCE_RE.match(inner)
                if ref_m:
                    rep = ref_m.group(1)
                elif src_m:
                    rep = f"{src_m.group(1)}.{src_m.group(2)}"
                else:
                    ctx = _previous_code_context(out)
                    next_non_ws = content[end + 2 :].lstrip()[:1]
                    if _LIMIT_KW_BEFORE_RE.search(ctx):
                        rep = "100"
                    elif _TABLE_KW_BEFORE_RE.search(ctx) or ctx.endswith(".") or next_non_ws == ".":
                        rep = "__lh_var__"
                    else:
                        rep = "'__lh_var__'"

                out.append(_preserve_newlines(raw, rep))
                i = end + 2
                continue

        # Shell / DolphinScheduler / DataWorks ${...} or #{...}, plus bare shell/groovy $var
        if ch in ("$", "#") and (nxt == "{" or (ch == "$" and re.match(r"[A-Za-z_]", nxt or ""))):
            if nxt == "{":
                end = content.find("}", i + 2)
                inner = content[i + 2 : end].strip() if end != -1 else ""
                close = end + 1
            else:
                m_var = _BARE_VAR_RE.match(content, i)
                end = m_var.end() - 1
                inner = m_var.group(0)[1:]
                close = end + 1
            if end != -1:
                raw = content[i:close]
                vars_found.add(inner)

                ctx = _previous_code_context(out)
                next_non_ws = content[close:].lstrip()[:1]
                if _LIMIT_KW_BEFORE_RE.search(ctx):
                    rep = "100"
                elif _TABLE_KW_BEFORE_RE.search(ctx) or ctx.endswith(".") or next_non_ws == ".":
                    rep = "__lh_var__"
                else:
                    rep = "'__lh_var__'"

                out.append(_preserve_newlines(raw, rep))
                i = close
                continue

        out.append(ch)
        i += 1

    # Also record variables that appeared inside quoted strings (e.g. '${biz_date}')
    for m in _QUOTED_VAR_SCAN_RE.finditer(content):
        name = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        if name:
            vars_found.add(name)

    return "".join(out), sorted(vars_found), sorted(set(dropped_branch_lines))


def preprocess_sql_templates(content: str) -> tuple[str, list[str]]:
    """Sanitize scheduler & Jinja macros (`${var}`, `#{var}`, `{{ ds }}`, `{{ ref(...) }}`)
    outside SQL string literals while preserving exact 1-based line counts.

    Returns `(sanitized_sql, sorted_unique_variables)`.
    """
    sanitized, vars_found, _ = preprocess_sql_templates_detailed(content)
    return sanitized, vars_found


# --- Engine-specific clause normalization (second-chance parsing pass) ---

_INSERT_HEAD_RE = re.compile(r"^\s*INSERT\s+(?:OVERWRITE\s+)?(?:TABLE\s+|INTO\s+)?[`\w.$]+", re.IGNORECASE)
_WITH_LABEL_RE = re.compile(r"\bWITH\s+LABEL\s+(?:`[^`]+`|'[^']+'|\"[^\"]+\"|[\w$]+)", re.IGNORECASE)
_INSERT_PROPERTIES_RE = re.compile(r"\bPROPERTIES\s*\(", re.IGNORECASE)
_INSERT_BODY_RE = re.compile(r"\b(SELECT|WITH|VALUES)\b", re.IGNORECASE)
_FROM_BARE_PARTITION_RE = re.compile(r"(\b(?:FROM|JOIN)\s+[`\w.]+)\s+PARTITION\s+([`\w]+)", re.IGNORECASE)
_ALTER_DROP_PARTITION_RE = re.compile(r"\bDROP\s+PARTITION\s+(IF\s+EXISTS\s+)?([`\w]+)", re.IGNORECASE)
_STATEMENT_SET_PREFIX_RE = re.compile(r"^\s*EXECUTE\s+STATEMENT\s+SET\s+BEGIN\b", re.IGNORECASE)
_REPLACE_TABLE_RE = re.compile(r"^(\s*)REPLACE\s+TABLE\b", re.IGNORECASE)
_FLINK_WINDOW_TVF_RE = re.compile(
    r"\bTABLE\s*\(\s*(?:TUMBLE|HOP|CUMULATE)\s*\(\s*TABLE\s+([`\w.]+)\s*,",
    re.IGNORECASE,
)
_FOR_SYSTEM_TIME_RE = re.compile(
    r"\bFOR\s+SYSTEM_TIME\s+AS\s+OF\s+[`\w.]+(?:\s*\([^)]*\))?",
    re.IGNORECASE,
)
_EXTRA_DROP_PARTITION_RE = re.compile(
    r",\s*DROP\s+PARTITION\s+(?:IF\s+EXISTS\s+)?(?:\([^)]*\)|[`\w]+)",
    re.IGNORECASE,
)


def _blank(text: str) -> str:
    """Replace every character with a space while keeping newlines (line numbers preserved)."""
    return "".join("\n" if ch == "\n" else " " for ch in text)


def _balanced_paren(text: str, open_idx: int) -> tuple[int, int]:
    """Return `(open_idx, close_idx)` of the balanced parenthesis block starting at `open_idx`."""
    _, close_idx, _ = extract_balanced_parens_checked(text, open_idx)
    return open_idx, close_idx


def normalize_engine_syntax(sql: str) -> str:
    """Rewrite valid Doris/StarRocks/Flink/Spark clauses that sqlglot cannot parse.

    Applied only as a second-chance pass; every rewrite keeps the line count intact.
    """
    head = sql.lstrip()[:200]
    upper = head.upper()
    out = sql

    if "$$" in out:
        rebuilt: list[str] = []
        for kind, start, end in iter_sql_segments(out):
            seg = out[start:end]
            if kind == "dollar" and seg.startswith("$$") and seg.endswith("$$") and len(seg) >= 4:
                inner = seg[2:-2].replace("'", "''")
                rebuilt.append(f"'{inner}'")
            else:
                rebuilt.append(seg)
        out = "".join(rebuilt)

    if upper.startswith("INSERT") and _INSERT_HEAD_RE.match(sql):
        out = _WITH_LABEL_RE.sub(lambda m: _blank(m.group(0)), out)
        body = _INSERT_BODY_RE.search(out)
        props = _INSERT_PROPERTIES_RE.search(out)
        if props and (body is None or props.start() < body.start()):
            open_idx, close_idx = _balanced_paren(out, props.end() - 1)
            out = out[: props.start()] + _blank(out[props.start() : close_idx + 1]) + out[close_idx + 1 :]

    if upper.startswith("ALTER"):
        def _paren_partition(m: re.Match[str]) -> str:
            return f"DROP PARTITION {_blank(m.group(1) or '')}({m.group(2)})"

        out = _ALTER_DROP_PARTITION_RE.sub(_paren_partition, out)
        out = _EXTRA_DROP_PARTITION_RE.sub(lambda m: _blank(m.group(0)), out)

    if _STATEMENT_SET_PREFIX_RE.match(out):
        out = _STATEMENT_SET_PREFIX_RE.sub(lambda m: _blank(m.group(0)), out)
    if _REPLACE_TABLE_RE.match(out):
        out = _REPLACE_TABLE_RE.sub(lambda m: f"{m.group(1)}CREATE OR REPLACE TABLE", out)

    # Doris partition selection: `FROM t PARTITION p1` (bare) -> `FROM t PARTITION (p1)`
    out = _FROM_BARE_PARTITION_RE.sub(
        lambda m: m.group(0) if m.group(2).upper() == "BY" else f"{m.group(1)} PARTITION ({m.group(2)})",
        out,
    )

    out = _FOR_SYSTEM_TIME_RE.sub(lambda m: _blank(m.group(0)), out)

    # Flink Window TVF: `TABLE(TUMBLE(TABLE orders, DESCRIPTOR(ts), ...))` -> `orders`
    while True:
        tvf_m = _FLINK_WINDOW_TVF_RE.search(out)
        if not tvf_m:
            break
        outer_open = out.find("(", tvf_m.start())
        if outer_open == -1:
            break
        _, close_idx = _balanced_paren(out, outer_open)
        span_nl = out[tvf_m.start() : close_idx + 1].count("\n")
        rep = tvf_m.group(1) + ("\n" * span_nl)
        out = out[: tvf_m.start()] + rep + out[close_idx + 1 :]
    return out
