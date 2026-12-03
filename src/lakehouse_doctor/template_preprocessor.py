"""SQL scheduler template preprocessor preserving exact line numbers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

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


_JINJA_TAG_RE = re.compile(r"\{%-?\s*(.*?)\s*-?%\}", re.DOTALL)
_JINJA_CTRL_KW_RE = re.compile(r"^(if|elif|else|endif|for|macro|call)\b", re.IGNORECASE)


@dataclass(slots=True)
class _JinjaCondBlock:
    branches: list[list[Any]]
    has_else: bool
    start_line: int
    raw_newlines: int


def _count_node_newlines(nodes: list[Any]) -> int:
    total = 0
    for node in nodes:
        if isinstance(node, str):
            total += node.count("\n")
        else:
            total += node.raw_newlines
    return total


def expand_jinja_branches(content: str, max_variants: int = 16) -> tuple[list[str], list[int]]:
    """Expand Jinja `{% if / elif / else / endif %}` blocks into all branch SQL variants.

    Preserves exact 1-based line numbers in every variant by replacing unselected branches
    with identical newline counts, ignores `{% ... %}` inside SQL strings/comments, and
    returns `(variants, indeterminate_lines)` where unsupported constructs (`for`/`macro`/`call`)
    or variant truncation (> `max_variants`) populate `indeterminate_lines`.
    """
    if "{%" not in content:
        return [content], []

    indeterminate_lines: list[int] = []
    root_nodes: list[Any] = []
    # Stack entries: (branches_list_of_node_lists, current_branch_nodes, has_else, start_line, raw_start_offset)
    frame_stack: list[tuple[list[list[Any]], bool, int]] = []
    # Also track node_list stack: root_nodes is bottom; each open frame's current branch is top
    cur_list: list[Any] = root_nodes
    branch_target_stack: list[list[Any]] = [root_nodes]

    for kind, seg_start, seg_end in iter_sql_segments(content):
        if kind != "code":
            cur_list.append(content[seg_start:seg_end])
            continue

        pos = seg_start
        while pos < seg_end:
            m = _JINJA_TAG_RE.search(content, pos, seg_end)
            if m is None:
                if pos < seg_end:
                    cur_list.append(content[pos:seg_end])
                break

            if m.start() > pos:
                cur_list.append(content[pos : m.start()])

            raw_tag = m.group(0)
            inner = m.group(1).strip()
            kw_m = _JINJA_CTRL_KW_RE.match(inner)
            tag_line = content.count("\n", 0, m.start()) + 1
            tag_nl = "\n" * raw_tag.count("\n")

            if not kw_m:
                cur_list.append(" " + tag_nl)
                pos = m.end()
                continue

            kw = kw_m.group(1).lower()
            if kw == "if":
                cur_list.append(" " + tag_nl)
                first_branch: list[Any] = []
                frame_stack.append(([first_branch], False, tag_line))
                branch_target_stack.append(first_branch)
                cur_list = first_branch
            elif kw == "elif":
                if frame_stack:
                    branches, has_else, st_line = frame_stack[-1]
                    branches[-1].append(" " + tag_nl)
                    if not has_else:
                        next_br: list[Any] = []
                        branches.append(next_br)
                        branch_target_stack[-1] = next_br
                        cur_list = next_br
                    else:
                        indeterminate_lines.append(tag_line)
                else:
                    indeterminate_lines.append(tag_line)
                    cur_list.append(" " + tag_nl)
            elif kw == "else":
                if frame_stack:
                    branches, _, st_line = frame_stack[-1]
                    branches[-1].append(" " + tag_nl)
                    else_br: list[Any] = []
                    branches.append(else_br)
                    frame_stack[-1] = (branches, True, st_line)
                    branch_target_stack[-1] = else_br
                    cur_list = else_br
                else:
                    indeterminate_lines.append(tag_line)
                    cur_list.append(" " + tag_nl)
            elif kw == "endif":
                if frame_stack:
                    branches, has_else, st_line = frame_stack.pop()
                    branch_target_stack.pop()
                    cur_list = branch_target_stack[-1]
                    branches[-1].append(" " + tag_nl)
                    # Total newlines inside block = max/sum across serialized branches:
                    # Wait! In linear source order, total newlines across ALL branches = sum of branch newlines!
                    # Let's pad unselected branches cleanly per-branch during rendering below.
                    cur_list.append(
                        _JinjaCondBlock(
                            branches=branches,
                            has_else=has_else,
                            start_line=st_line,
                            raw_newlines=sum(_count_node_newlines(b) for b in branches),
                        )
                    )
                else:
                    indeterminate_lines.append(tag_line)
                    cur_list.append(" " + tag_nl)
            else:  # for / macro / call
                indeterminate_lines.append(tag_line)
                cur_list.append(" " + tag_nl)

            pos = m.end()

    # Unclosed {% if %} fallback
    if frame_stack:
        while frame_stack:
            branches, has_else, st_line = frame_stack.pop()
            branch_target_stack.pop()
            cur_list = branch_target_stack[-1]
            indeterminate_lines.append(st_line)
            cur_list.append(
                _JinjaCondBlock(
                    branches=branches,
                    has_else=has_else,
                    start_line=st_line,
                    raw_newlines=sum(_count_node_newlines(b) for b in branches),
                )
            )

    # IMPORTANT: Preserve exact 1-based line numbers when selecting branch k among [b0, b1, ...]:
    # prefix before b_k must emit newlines of b0..b_{k-1}, and suffix after b_k must emit newlines of b_{k+1}..b_{n-1}!
    def _render_block_variants(nodes: list[Any]) -> list[str]:
        variants = [""]
        for node in nodes:
            if isinstance(node, str):
                variants = [v + node for v in variants]
                continue
            assert isinstance(node, _JinjaCondBlock)
            option_strs: list[str] = []
            seen_opts: set[str] = set()
            all_br = node.branches
            br_nl_counts = [_count_node_newlines(b) for b in all_br]

            for idx_b, br_nodes in enumerate(all_br):
                prefix_blank = "\n" * sum(br_nl_counts[:idx_b])
                suffix_blank = "\n" * sum(br_nl_counts[idx_b + 1 :])
                expanded_inner = _render_block_variants(br_nodes)
                for inner_s in expanded_inner:
                    full_opt = f"{prefix_blank}{inner_s}{suffix_blank}"
                    if not full_opt.strip():
                        full_opt = (" " + ("\n" * sum(br_nl_counts)))
                    if full_opt not in seen_opts:
                        seen_opts.add(full_opt)
                        option_strs.append(full_opt)

            if not node.has_else:
                skip_opt = " " + ("\n" * sum(br_nl_counts))
                if skip_opt not in seen_opts:
                    seen_opts.add(skip_opt)
                    option_strs.append(skip_opt)

            if len(variants) * len(option_strs) <= max_variants:
                variants = [v + opt for v in variants for opt in option_strs]
            else:
                indeterminate_lines.append(node.start_line)
                capped: list[str] = []
                for opt in option_strs:
                    if len(capped) >= max_variants:
                        break
                    capped.append(variants[0] + opt)
                for v in variants[1:]:
                    if len(capped) >= max_variants:
                        break
                    capped.append(v + option_strs[0])
                variants = capped
        return variants

    variants = _render_block_variants(root_nodes)
    return variants, sorted(set(indeterminate_lines))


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
