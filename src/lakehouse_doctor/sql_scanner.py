"""Canonical SQL lexical scanner shared across splitting, templates, comments, catalog, and online guards."""

from __future__ import annotations

import re
from collections.abc import Iterator

_SCAN_START_RE = re.compile(r"--|#(?!\{)|/\*|\$\$|'|\"|`")
_TEMPLATE_SCAN_START_RE = re.compile(
    r"\{%|\{\{|\{#|\$\[|\$\{|#\{|\$[A-Za-z_]\w*|" + _SCAN_START_RE.pattern
)
_SINGLE_QUOTE_TOKEN_RE = re.compile(r"\\.|''|'")
_DOUBLE_QUOTE_TOKEN_RE = re.compile(r'\\.|""|"')
_BACKTICK_TOKEN_RE = re.compile(r"``|`")
_PAREN_RE = re.compile(r"[()]")
_LEADING_WS_RE = re.compile(r"[ \t\r\n]*")
TABLE_DDL_HEADER_RE = re.compile(
    r"^\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?|REPLACE\s+)(?:EXTERNAL\s+|TEMPORARY\s+)?TABLE\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?([`\w.$]+)",
    re.IGNORECASE,
)
_TEMPLATE_QUOTED = r"'(?:\\.|[^'\\])*'" r'|"(?:\\.|[^"\\])*"'
_TEMPLATE_END_RE = {
    token: re.compile(
        rf"""(?:{_TEMPLATE_QUOTED}|(?!{re.escape(end)})[^'"])*{re.escape(end)}""", re.DOTALL
    )
    for token, end in (("{%", "%}"), ("{{", "}}"), ("$[", "]"))
}


def iter_sql_segments(
    text: str, *, templates: bool = False, start_pos: int = 0
) -> Iterator[tuple[str, int, int]]:
    """Yield contiguous `(kind, start, end)` segments with absolute offsets.

    `start_pos` must be outside SQL quotes, comments, and template tokens.

    Kinds:
      - `'code'`: normal SQL tokens outside quotes and comments
      - `'single'`: single-quoted string `'...'`
      - `'double'`: double-quoted string/identifier `"..."`
      - `'backtick'`: backtick-quoted identifier `` `...` ``
      - `'dollar'`: dollar-quoted literal `$$...$$`
      - `'line_comment'`: `-- ...` or MySQL `# ...` (excluding `#{var}` placeholders)
      - `'block_comment'`: `/* ... */` (non-hint block comment)
      - `'hint'`: `/*+ ... */` (optimizer hint block comment)

    With `templates=True`, active template tokens are recognized before SQL quotes.
    """
    n = len(text)
    i = code_start = start_pos
    start_re = _TEMPLATE_SCAN_START_RE if templates else _SCAN_START_RE

    while i < n:
        match = start_re.search(text, i)
        if match is None:
            if code_start < n:
                yield ("code", code_start, n)
            break

        i = match.start()
        if i > code_start:
            yield ("code", code_start, i)

        tok = match.group(0)
        if tok in _TEMPLATE_END_RE:
            closing = _TEMPLATE_END_RE[tok].match(text, match.end())
            if closing is not None:
                end = closing.end()
                yield ("jinja_tag" if tok == "{%" else "template_var", i, end)
            else:
                end = match.end()
                yield ("jinja_unclosed" if tok == "{%" else "code", i, end)
        elif tok in {"{#", "${", "#{"}:
            delimiter = "#}" if tok == "{#" else "}"
            close = text.find(delimiter, match.end())
            if tok == "{#":
                end = n if close == -1 else close + len(delimiter)
                kind = "jinja_comment"
            else:
                end = match.end() if close == -1 else close + len(delimiter)
                kind = "code" if close == -1 else "template_var"
            yield (kind, i, end)
        elif tok == "--":
            nl = text.find("\n", i + 2)
            end = n if nl == -1 else nl
            yield ("line_comment", i, end)
        elif tok == "#":
            nl = text.find("\n", i + 1)
            end = n if nl == -1 else nl
            yield ("line_comment", i, end)
        elif tok == "/*":
            close = text.find("*/", i + 2)
            end = n if close == -1 else close + 2
            kind = "hint" if (i + 2 < n and text[i + 2] == "+") else "block_comment"
            yield (kind, i, end)
        elif tok == "$$":
            close = text.find("$$", i + 2)
            end = n if close == -1 else close + 2
            yield ("dollar", i, end)
        elif tok == "'":
            j = i + 1
            end = n
            while j < n:
                qm = _SINGLE_QUOTE_TOKEN_RE.search(text, j)
                if qm is None:
                    break
                if qm.group(0) == "'":
                    end = qm.end()
                    break
                j = qm.end()
            yield ("single", i, end)
        elif tok == '"':
            j = i + 1
            end = n
            while j < n:
                qm = _DOUBLE_QUOTE_TOKEN_RE.search(text, j)
                if qm is None:
                    break
                if qm.group(0) == '"':
                    end = qm.end()
                    break
                j = qm.end()
            yield ("double", i, end)
        elif tok == "`":
            end = n
            for qm in _BACKTICK_TOKEN_RE.finditer(text, i + 1):
                if qm.group() == "`":
                    end = qm.end()
                    break
            yield ("backtick", i, end)
        else:  # bare $variable
            end = match.end()
            yield ("template_var", i, end)

        i = end
        code_start = i


def blank_non_newlines(text: str) -> str:
    """Replace every character except newlines with a space."""
    if "\n" not in text:
        return " " * len(text)
    return "\n".join(" " * len(line) for line in text.split("\n"))


def blank_sql_comments(text: str, keep_hints: bool = False) -> str:
    """Replace SQL comments with spaces of identical length while preserving newlines."""
    if "--" not in text and "/*" not in text and "#" not in text:
        return text
    parts: list[str] = []
    for kind, start, end in iter_sql_segments(text):
        seg = text[start:end]
        if kind in {"line_comment", "block_comment"} or (kind == "hint" and not keep_hints):
            parts.append(blank_non_newlines(seg))
        else:
            parts.append(seg)
    return "".join(parts)


def strip_non_hint_comments_scanned(text: str) -> str:
    """Strip `--`, `#`, and `/* ... */` comments (preserving `/*+ ... */` hints and newlines)."""
    if "--" not in text and "/*" not in text and "#" not in text:
        return text
    parts: list[str] = []
    for kind, start, end in iter_sql_segments(text):
        seg = text[start:end]
        if kind == "line_comment":
            continue
        if kind == "block_comment":
            nl = seg.count("\n")
            if nl:
                parts.append("\n" * nl)
            continue
        parts.append(seg)
    return "".join(parts)


def has_unquoted_semicolon(text: str) -> bool:
    """Return True if `text` contains `;` in an active SQL code segment."""
    return any(
        text.find(";", start, end) != -1
        for kind, start, end in iter_sql_segments(text)
        if kind == "code"
    )


def extract_balanced_parens_checked(text: str, open_idx: int) -> tuple[str, int, bool]:
    """Extract content inside `(...)` starting at `open_idx`; return `(inner, close_idx, closed_ok)`."""
    depth = 0
    for kind, start, end in iter_sql_segments(text, start_pos=open_idx):
        if kind != "code":
            continue
        for paren in _PAREN_RE.finditer(text, start, end):
            if paren[0] == "(":
                depth += 1
            else:
                depth -= 1
                if depth == 0:
                    idx = paren.start()
                    return text[open_idx + 1 : idx], idx, True
    return text[open_idx + 1 :], max(open_idx, len(text) - 1), False


def has_balanced_parens(text: str) -> bool:
    """Return True if parentheses in `text` (outside quotes and comments) are balanced."""
    depth = 0
    for kind, start, end in iter_sql_segments(text):
        if kind != "code":
            continue
        for paren in _PAREN_RE.finditer(text, start, end):
            if paren[0] == "(":
                depth += 1
            else:
                depth -= 1
                if depth < 0:
                    return False
    return depth == 0


def _strip_leading_comments_and_ws(text: str, base_line: int) -> tuple[str, int]:
    """Strip leading whitespace and SQL comments while advancing the 1-based line number."""
    n = len(text)
    i = 0
    line = base_line

    while i < n:
        ws_end = _LEADING_WS_RE.match(text, i).end()
        line += text.count("\n", i, ws_end)
        i = ws_end
        if i == n:
            break
        ch = text[i]
        if text.startswith("--", i) or (ch == "#" and (i + 1 >= n or text[i + 1] != "{")):
            nl = text.find("\n", i)
            if nl == -1:
                return "", line
            line += 1
            i = nl + 1
            continue
        if text.startswith("/*", i) and not text.startswith("/*+", i):
            end = text.find("*/", i + 2)
            if end == -1:
                return "", line
            line += text.count("\n", i, end + 2)
            i = end + 2
            continue
        break

    return text[i:].rstrip(), line


def split_sql_statements(content: str) -> list[tuple[str, int, int]]:
    """Split SQL text into `(statement_sql, start_line, end_line)` ignoring strings/comments."""
    statements: list[tuple[str, int, int]] = []
    stmt_start_idx = 0
    stmt_start_line = 1
    cur_line = 1

    for kind, start, end in iter_sql_segments(content):
        if kind != "code":
            cur_line += content.count("\n", start, end)
            continue
        pos = start
        while (idx := content.find(";", pos, end)) != -1:
            cur_line += content.count("\n", pos, idx)
            raw_chunk = content[stmt_start_idx:idx]
            cleaned, code_start_line = _strip_leading_comments_and_ws(raw_chunk, stmt_start_line)
            if cleaned:
                end_line = code_start_line + cleaned.count("\n")
                statements.append((cleaned, code_start_line, end_line))
            pos = stmt_start_idx = idx + 1
            stmt_start_line = cur_line
        cur_line += content.count("\n", pos, end)

    if stmt_start_idx < len(content):
        raw_chunk = content[stmt_start_idx:]
        cleaned, code_start_line = _strip_leading_comments_and_ws(raw_chunk, stmt_start_line)
        if cleaned:
            end_line = code_start_line + cleaned.count("\n")
            statements.append((cleaned, code_start_line, end_line))

    return statements
