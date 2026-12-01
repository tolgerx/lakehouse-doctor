"""Inline suppression comment parser (`lh-doctor: disable` / `noqa`)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_DISABLE_FILE_RE = re.compile(
    r"lh-doctor:\s*disable-file(?:\s*=\s*([A-Za-z0-9_,\s*]+))?",
    re.IGNORECASE,
)
_DISABLE_NEXT_LINE_RE = re.compile(
    r"lh-doctor:\s*disable-next-line(?:\s*=\s*([A-Za-z0-9_,\s*]+))?",
    re.IGNORECASE,
)
_DISABLE_RE = re.compile(
    r"lh-doctor:\s*disable(?!-file\b|-next-line\b)(?:\s*=\s*([A-Za-z0-9_,\s*]+))?",
    re.IGNORECASE,
)
_NOQA_RE = re.compile(
    r"\bnoqa\b(?:\s*[:=]\s*([A-Za-z0-9_,\s*]+))?",
    re.IGNORECASE,
)


def _parse_rule_list(raw: str | None) -> set[str]:
    """Parse a comma/space-separated rule list into uppercase IDs or `{'*'}`."""
    if not raw or not raw.strip():
        return {"*"}
    tokens = [tok.strip().upper() for tok in re.split(r"[\s,]+", raw.strip()) if tok.strip()]
    if not tokens or "ALL" in tokens or "*" in tokens:
        return {"*"}
    return set(tokens)


@dataclass(slots=True)
class SuppressionMap:
    """File, line, and statement-level suppression rules parsed from SQL comments."""

    file_disabled: set[str] = field(default_factory=set)
    line_disabled: dict[int, set[str]] = field(default_factory=dict)
    statement_disabled: dict[int, set[str]] = field(default_factory=dict)
    after_semicolon_disabled: dict[int, set[str]] = field(default_factory=dict)

    def is_suppressed(
        self,
        rule_id: str,
        diag_line: int,
        stmt_start_line: int,
        stmt_end_line: int | None = None,
    ) -> bool:
        """Return True if `rule_id` is suppressed at `diag_line` or statement boundaries."""
        rid = rule_id.upper()
        if "*" in self.file_disabled or rid in self.file_disabled:
            return True
        line_rules = self.line_disabled.get(diag_line)
        if line_rules and ("*" in line_rules or rid in line_rules):
            return True
        stmt_rules = self.statement_disabled.get(stmt_start_line)
        if stmt_rules and ("*" in stmt_rules or rid in stmt_rules):
            return True
        if stmt_end_line is not None:
            end_rules = self.after_semicolon_disabled.get(stmt_end_line)
            if end_rules and ("*" in end_rules or rid in end_rules):
                return True
        return False


def strip_non_hint_comments(sql: str) -> str:
    """Remove `--` and `/* ... */` comments (keeping `/*+ ... */` hints and newlines)."""
    out: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    in_backtick = False

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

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

        if ch == "-" and nxt == "-":
            nl = sql.find("\n", i + 2)
            if nl == -1:
                break
            i = nl
            continue

        if ch == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            if end == -1:
                break
            is_hint = i + 2 < n and sql[i + 2] == "+"
            if is_hint:
                out.append(sql[i : end + 2])
            else:
                newlines = sql[i : end + 2].count("\n")
                if newlines:
                    out.append("\n" * newlines)
            i = end + 2
            continue

        out.append(ch)
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "`":
            in_backtick = True
        i += 1

    return "".join(out)


def _extract_directives(comment_body: str) -> list[tuple[str, set[str]]]:
    """Extract ordered `(kind, rules)` directives from a comment body."""
    found: list[tuple[str, set[str]]] = []
    for match in _DISABLE_FILE_RE.finditer(comment_body):
        found.append(("file", _parse_rule_list(match.group(1))))
    for match in _DISABLE_NEXT_LINE_RE.finditer(comment_body):
        found.append(("next_line", _parse_rule_list(match.group(1))))
    for match in _DISABLE_RE.finditer(comment_body):
        found.append(("disable", _parse_rule_list(match.group(1))))
    for match in _NOQA_RE.finditer(comment_body):
        found.append(("disable", _parse_rule_list(match.group(1))))
    return found


def parse_suppressions(content: str) -> SuppressionMap:
    """Parse `lh-doctor` and `noqa` suppression comments while ignoring string literals."""
    smap = SuppressionMap()
    pending_stmt: set[str] = set()
    pending_next_line_stmt: set[str] = set()

    in_single = False
    in_double = False
    in_backtick = False
    in_block = False
    block_buf: list[str] = []
    block_has_code_before = False

    lines = content.splitlines()
    for line_no, line in enumerate(lines, start=1):
        i = 0
        n = len(line)
        has_code_on_line = False
        saw_semicolon = False
        line_comments: list[tuple[str, bool, bool]] = []

        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ""

            if in_block:
                end_idx = line.find("*/", i)
                if end_idx == -1:
                    block_buf.append(line[i:])
                    i = n
                else:
                    block_buf.append(line[i:end_idx])
                    line_comments.append(
                        ("".join(block_buf), block_has_code_before, saw_semicolon)
                    )
                    block_buf = []
                    in_block = False
                    i = end_idx + 2
                continue

            if in_single:
                has_code_on_line = True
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
                has_code_on_line = True
                if ch == "\\" and nxt:
                    i += 2
                    continue
                if ch == '"' and nxt == '"':
                    i += 2
                    continue
                if ch == '"':
                    in_double = False
                i += 1
                continue

            if in_backtick:
                has_code_on_line = True
                if ch == "`":
                    in_backtick = False
                i += 1
                continue

            if ch == "-" and nxt == "-":
                line_comments.append((line[i + 2 :], has_code_on_line, saw_semicolon))
                break

            if ch == "/" and nxt == "*":
                block_has_code_before = has_code_on_line
                end_idx = line.find("*/", i + 2)
                if end_idx == -1:
                    in_block = True
                    block_buf = [line[i + 2 :]]
                    i = n
                else:
                    line_comments.append(
                        (line[i + 2 : end_idx], has_code_on_line, saw_semicolon)
                    )
                    i = end_idx + 2
                continue

            if not ch.isspace():
                has_code_on_line = True
                saw_semicolon = ch == ";"

            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == "`":
                in_backtick = True
            i += 1

        if in_block:
            block_buf.append("\n")

        if has_code_on_line:
            if pending_stmt:
                smap.statement_disabled.setdefault(line_no, set()).update(pending_stmt)
                smap.line_disabled.setdefault(line_no, set()).update(pending_stmt)
                pending_stmt.clear()
            if pending_next_line_stmt:
                smap.statement_disabled.setdefault(line_no, set()).update(pending_next_line_stmt)
                pending_next_line_stmt.clear()

        for body, code_before, after_semi in line_comments:
            for kind, rules in _extract_directives(body):
                if kind == "file":
                    smap.file_disabled.update(rules)
                elif kind == "next_line":
                    smap.line_disabled.setdefault(line_no + 1, set()).update(rules)
                    pending_next_line_stmt.update(rules)
                elif after_semi:
                    smap.line_disabled.setdefault(line_no, set()).update(rules)
                    smap.after_semicolon_disabled.setdefault(line_no, set()).update(rules)
                elif code_before or has_code_on_line:
                    smap.line_disabled.setdefault(line_no, set()).update(rules)
                else:
                    pending_stmt.update(rules)

    return smap
