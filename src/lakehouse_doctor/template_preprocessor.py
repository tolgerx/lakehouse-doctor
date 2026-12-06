"""SQL scheduler template preprocessor preserving exact line numbers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import groupby
from typing import Any

from .sql_scanner import blank_non_newlines, extract_balanced_parens_checked, iter_sql_segments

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
    r"(?:\$\{([^}]+)\}|\#\{([^}]+)\}|\{\{\s*([^{}]+?)\s*\}\}|\$\[([^]]+)\])"
)
_JINJA_CTRL_KW_RE = re.compile(
    r"^(if|elif|else|endif|for|endfor|macro|endmacro|call|endcall)\b", re.IGNORECASE
)
_NEXT_NON_WS_RE = re.compile(r"\s*(\S)")


def _preserve_newlines(raw: str, replacement: str) -> str:
    return replacement + ("\n" * raw.count("\n"))


def _jinja_keyword(raw: str) -> str:
    match = _JINJA_CTRL_KW_RE.match(raw[2:-2].removeprefix("-").strip())
    return match.group(1).lower() if match else ""


def is_template_value(value: str) -> bool:
    return value == "__lh_var__" or bool(_QUOTED_VAR_SCAN_RE.search(value))


def preprocess_sql_templates_detailed(
    content: str,
    *,
    limit_placeholder: str = "100",
) -> tuple[str, list[str], list[int]]:
    """Sanitize scheduler and Jinja macros, selecting the first conditional branch."""
    if not any(token in content for token in ("$", "{{", "{%", "{#", "#{")):
        return content, [], []

    out: list[str] = []
    vars_found: set[str] = set()
    dropped_branch_lines: list[int] = []
    frames: list[tuple[str, bool]] = []
    cur_line = 1

    for kind, start, end in iter_sql_segments(content, templates=True):
        raw = content[start:end]
        line = cur_line
        cur_line += raw.count("\n")
        dropping = frames[-1][1] if frames else False
        if kind == "jinja_tag":
            kw = _jinja_keyword(raw)
            if kw in {"if", "for", "macro", "call"}:
                frames.append((kw, dropping))
            elif kw in {"elif", "else"} and frames and frames[-1][0] == "if":
                if len(frames) == 1 or not frames[-2][1]:
                    dropped_branch_lines.append(line)
                frames[-1] = ("if", True)
            elif kw.startswith("end") and frames and frames[-1][0] == kw[3:]:
                frames.pop()
            out.append(_preserve_newlines(raw, " "))
        elif dropping or kind == "jinja_comment":
            out.append(_preserve_newlines(raw, " "))
        elif kind == "template_var":
            if raw.startswith("{{"):
                inner = raw[2:-2].removeprefix("-").removesuffix("-").strip()
            elif raw.startswith(("${", "#{", "$[")):
                inner = raw[2:-1].strip()
            else:
                inner = raw[1:]
            vars_found.add(inner)

            ref = _REF_RE.match(inner) if raw.startswith("{{") else None
            source = _SOURCE_RE.match(inner) if raw.startswith("{{") else None
            if ref:
                replacement = ref.group(1)
            elif source:
                replacement = f"{source.group(1)}.{source.group(2)}"
            else:
                context = "".join(part[-64:] for part in out[-12:])[-64:]
                next_match = _NEXT_NON_WS_RE.match(content, end)
                if _LIMIT_KW_BEFORE_RE.search(context):
                    replacement = limit_placeholder
                elif (
                    _TABLE_KW_BEFORE_RE.search(context)
                    or context.endswith(".")
                    or (next_match and next_match[1] == ".")
                ):
                    replacement = "__lh_var__"
                else:
                    replacement = "'__lh_var__'"
            out.append(_preserve_newlines(raw, replacement))
        else:
            out.append(raw)
            if kind in {"single", "double", "dollar"}:
                for match in _QUOTED_VAR_SCAN_RE.finditer(content, start, end):
                    name = match[match.lastindex].strip()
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
    frame_stack: list[tuple[list[list[Any]], bool, int]] = []
    dynamic_frames: list[tuple[str, int]] = []
    branch_target_stack: list[list[Any]] = [root_nodes]
    cur_line = 1

    for kind, start, end in iter_sql_segments(content, templates=True):
        cur_list = branch_target_stack[-1]
        raw = content[start:end]
        tag_line = cur_line
        cur_line += raw.count("\n")
        if kind not in {"jinja_tag", "jinja_unclosed"}:
            cur_list.append(raw)
            continue

        blank_tag = " " + "\n" * (cur_line - tag_line)
        cur_list.append(blank_tag)
        if kind == "jinja_unclosed":
            indeterminate_lines.append(tag_line)
            continue

        kw = _jinja_keyword(raw)
        if kw == "if":
            first_branch: list[Any] = []
            frame_stack.append(([first_branch], False, tag_line))
            branch_target_stack.append(first_branch)
        elif kw in {"elif", "else"}:
            if dynamic_frames and dynamic_frames[-1][1] == len(frame_stack):
                continue  # The opening tag already marks this dynamic block as indeterminate.
            if not frame_stack or frame_stack[-1][1]:
                indeterminate_lines.append(tag_line)
                continue
            branches, _, start_line = frame_stack[-1]
            next_branch: list[Any] = []
            branches.append(next_branch)
            frame_stack[-1] = (branches, kw == "else", start_line)
            branch_target_stack[-1] = next_branch
        elif kw == "endif":
            if not frame_stack:
                indeterminate_lines.append(tag_line)
                continue
            branches, has_else, start_line = frame_stack.pop()
            branch_target_stack.pop()
            branch_target_stack[-1].append(
                _JinjaCondBlock(
                    branches=branches,
                    has_else=has_else,
                    start_line=start_line,
                    raw_newlines=sum(_count_node_newlines(b) for b in branches),
                )
            )
        elif kw in {"for", "macro", "call"}:
            dynamic_frames.append((kw, len(frame_stack)))
            indeterminate_lines.append(tag_line)
        elif kw.startswith("end"):
            if dynamic_frames and dynamic_frames[-1][0] == kw[3:]:
                dynamic_frames.pop()
            else:
                indeterminate_lines.append(tag_line)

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
        variants: list[list[str]] = [[]]
        for is_text, group in groupby(nodes, key=lambda node: isinstance(node, str)):
            if is_text:
                chunk = "".join(group)
                for variant in variants:
                    variant.append(chunk)
                continue
            for node in group:
                variants = _expand_block(node, variants)
        return ["".join(variant) for variant in variants]

    def _expand_block(node: _JinjaCondBlock, variants: list[list[str]]) -> list[list[str]]:
        options: dict[str, None] = {}
        prefix_lines = 0
        blank = " " + "\n" * node.raw_newlines
        for branch in node.branches:
            suffix_lines = node.raw_newlines - prefix_lines - _count_node_newlines(branch)
            prefix, suffix = "\n" * prefix_lines, "\n" * suffix_lines
            for inner in _render_block_variants(branch):
                options[f"{prefix}{inner}{suffix}" if inner.strip() else blank] = None
            prefix_lines = node.raw_newlines - suffix_lines

        if not node.has_else:
            options[blank] = None
        if len(variants) * len(options) <= max_variants:
            if len(options) == 1:
                option = next(iter(options))
                for variant in variants:
                    variant.append(option)
                return variants
            return [variant + [option] for variant in variants for option in options]

        indeterminate_lines.append(node.start_line)
        capped = [variants[0] + [option] for option in list(options)[:max_variants]]
        first_option = next(iter(options))
        capped.extend(v + [first_option] for v in variants[1 : 1 + max_variants - len(capped)])
        return capped

    variants = _render_block_variants(root_nodes)
    return variants, sorted(set(indeterminate_lines))


# --- Engine-specific clause normalization (second-chance parsing pass) ---

_INSERT_HEAD_RE = re.compile(
    r"^\s*INSERT\s+(?:OVERWRITE\s+)?(?:TABLE\s+|INTO\s+)?[`\w.$]+", re.IGNORECASE
)
_WITH_LABEL_RE = re.compile(
    r"\bWITH\s+LABEL\s+(?:`(?:``|[^`])+`|'(?:''|[^'])+'|\"(?:\"\"|[^\"])+\"|[\w$]+)", re.IGNORECASE
)
_WITH_LABEL_START_RE = re.compile(r"\bWITH\s+LABEL\s+", re.IGNORECASE)
_INSERT_PROPERTIES_RE = re.compile(r"\bPROPERTIES\s*\(", re.IGNORECASE)
_INSERT_BODY_RE = re.compile(r"\b(?:SELECT|WITH(?!\s+LABEL\b)|VALUES)\b", re.IGNORECASE)
_ALTER_HEAD_RE = re.compile(r"^\s*ALTER\b", re.IGNORECASE)
_FROM_BARE_PARTITION_RE = re.compile(
    r"(\b(?:FROM|JOIN)\s+[`\w.]+)\s+PARTITION\s+([`\w]+)", re.IGNORECASE
)
_ALTER_DROP_PARTITION_RE = re.compile(
    r"\bDROP\s+PARTITION\s+(?:(IF\s+EXISTS\s+)|(?!IF\s+EXISTS\b))([`\w]+)", re.IGNORECASE
)
_DROP_PARTITION_IF_EXISTS_RE = re.compile(r"\bDROP\s+PARTITION\s+(IF\s+EXISTS)\b", re.IGNORECASE)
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
    r",\s*DROP\s+PARTITION\s+(?:(?:IF\s+EXISTS\s+)|(?!IF\s+EXISTS\b))(?:\([^)]*\)|[`\w]+)",
    re.IGNORECASE,
)


def normalize_engine_syntax(sql: str) -> str:
    """Rewrite valid Doris/StarRocks/Flink/Spark clauses that sqlglot cannot parse.

    Applied only as a second-chance pass; every rewrite keeps the line count intact.
    """
    edits: list[tuple[int, int, str]] = []
    segments: list[str] = []
    for kind, start, end in iter_sql_segments(sql):
        raw = sql[start:end]
        if kind == "code":
            segments.append(raw)
        elif kind == "backtick":
            segments.append("`" + blank_non_newlines(raw[1:]).replace(" ", "_"))
        else:
            segments.append(blank_non_newlines(raw).replace(" ", "\0"))
            if kind == "dollar" and len(raw) >= 4 and raw.endswith("$$"):
                inner = raw[2:-2].replace("'", "''")
                edits.append((start, end, f"'{inner}'"))
    code = "".join(segments)

    def blank(start: int, end: int) -> None:
        edits.append((start, end, blank_non_newlines(sql[start:end])))

    if insert := _INSERT_HEAD_RE.match(code):
        pos = insert.end()
        body = _INSERT_BODY_RE.search(code, pos)
        if (
            (label_start := _WITH_LABEL_START_RE.search(code, pos, body.start() if body else len(code)))
            and (label := _WITH_LABEL_RE.match(sql, label_start.start()))
        ):
            blank(*label.span())
            if body and body.start() < label.end():
                body = _INSERT_BODY_RE.search(code, label.end())
        props = _INSERT_PROPERTIES_RE.search(code, pos, body.start() if body else len(code))
        if props:
            _, close_idx, closed = extract_balanced_parens_checked(sql, props.end() - 1)
            if closed:
                blank(props.start(), close_idx + 1)

    if _ALTER_HEAD_RE.match(code):
        for extra in _EXTRA_DROP_PARTITION_RE.finditer(code):
            blank(*extra.span())
        for conditional in _DROP_PARTITION_IF_EXISTS_RE.finditer(code):
            blank(*conditional.span(1))
        for part in _ALTER_DROP_PARTITION_RE.finditer(code):
            start, end = part.span(2)
            edits.append((start, end, f"({sql[start:end]})"))

    if prefix := _STATEMENT_SET_PREFIX_RE.match(code):
        blank(*prefix.span())
    if replacement := _REPLACE_TABLE_RE.match(code):
        start, end = replacement.end(1), replacement.end()
        edits.append((start, end, _preserve_newlines(sql[start:end], "CREATE OR REPLACE TABLE")))

    # Doris partition selection: `FROM t PARTITION p1` -> `FROM t PARTITION (p1)`.
    for part in _FROM_BARE_PARTITION_RE.finditer(code):
        start, end = part.span(2)
        if part[2].upper() != "BY":
            edits.append((start, end, f"({sql[start:end]})"))

    for time_clause in _FOR_SYSTEM_TIME_RE.finditer(code):
        blank(*time_clause.span())

    # Flink Window TVF: `TABLE(TUMBLE(TABLE orders, DESCRIPTOR(ts), ...))` -> `orders`.
    pos = 0
    while tvf := _FLINK_WINDOW_TVF_RE.search(code, pos):
        outer_open = code.index("(", tvf.start(), tvf.end())
        _, close_idx, closed = extract_balanced_parens_checked(sql, outer_open)
        if not closed:
            break
        pos = close_idx + 1
        start, end = tvf.span(1)
        raw_table = sql[start:end]
        extra_lines = sql.count("\n", tvf.start(), pos) - raw_table.count("\n")
        edits.append((tvf.start(), pos, raw_table + "\n" * extra_lines))

    if not edits:
        return sql
    chunks: list[str] = []
    pos = 0
    for start, end, replacement_text in sorted(edits, key=lambda edit: (edit[0], -edit[1])):
        if start >= pos:
            chunks.extend((sql[pos:start], replacement_text))
            pos = end
    chunks.append(sql[pos:])
    return "".join(chunks)
