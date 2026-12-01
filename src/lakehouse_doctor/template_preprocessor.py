"""SQL scheduler template preprocessor preserving exact line numbers."""

from __future__ import annotations

import re

_REF_RE = re.compile(
    r"^\s*ref\s*\((?:[^,)]*,\s*)?['\"]([^'\"]+)['\"]\s*\)\s*$",
    re.IGNORECASE,
)
_SOURCE_RE = re.compile(
    r"^\s*source\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)\s*$",
    re.IGNORECASE,
)
_TABLE_KW_BEFORE_RE = re.compile(
    r"\b(?:FROM|JOIN|INTO|TABLE|UPDATE)\s+$",
    re.IGNORECASE,
)
_LIMIT_KW_BEFORE_RE = re.compile(
    r"\b(?:LIMIT|OFFSET)\s+$",
    re.IGNORECASE,
)
_QUOTED_VAR_SCAN_RE = re.compile(
    r"(?:\$\{([^}]+)\}|\#\{([^}]+)\}|\{\{\s*([^{}]+?)\s*\}\})"
)


def _preserve_newlines(raw: str, replacement: str) -> str:
    nl_count = raw.count("\n")
    return replacement + ("\n" * nl_count)


def _previous_code_context(out_parts: list[str]) -> str:
    tail = "".join(out_parts[-12:])
    if len(tail) > 64:
        tail = tail[-64:]
    return tail


def preprocess_sql_templates(content: str) -> tuple[str, list[str]]:
    """Sanitize scheduler & Jinja macros (`${var}`, `#{var}`, `{{ ds }}`, `{{ ref(...) }}`)
    outside SQL string literals while preserving exact 1-based line counts.

    Returns `(sanitized_sql, sorted_unique_variables)`.
    """
    n = len(content)
    i = 0
    out: list[str] = []
    vars_found: set[str] = set()

    in_single = False
    in_double = False
    in_backtick = False
    in_line_comment = False
    in_block_comment = False

    while i < n:
        ch = content[i]
        nxt = content[i + 1] if i + 1 < n else ""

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

        # Comment and quote openers
        if ch == "-" and nxt == "-":
            in_line_comment = True
            out.append("--")
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            out.append("/*")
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

        # Shell / DolphinScheduler / DataWorks ${...} or #{...}
        if ch in ("$", "#") and nxt == "{":
            end = content.find("}", i + 2)
            if end != -1:
                raw = content[i : end + 1]
                inner = content[i + 2 : end].strip()
                vars_found.add(inner)

                ctx = _previous_code_context(out)
                next_non_ws = content[end + 1 :].lstrip()[:1]
                if _LIMIT_KW_BEFORE_RE.search(ctx):
                    rep = "100"
                elif _TABLE_KW_BEFORE_RE.search(ctx) or ctx.endswith(".") or next_non_ws == ".":
                    rep = "__lh_var__"
                else:
                    rep = "'__lh_var__'"

                out.append(_preserve_newlines(raw, rep))
                i = end + 1
                continue

        out.append(ch)
        i += 1

    # Also record variables that appeared inside quoted strings (e.g. '${biz_date}')
    for m in _QUOTED_VAR_SCAN_RE.finditer(content):
        name = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        if name:
            vars_found.add(name)

    return "".join(out), sorted(vars_found)
