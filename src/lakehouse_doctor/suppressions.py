"""Inline suppression comment parser (`lh-doctor: disable` / `noqa`)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .sql_scanner import strip_non_hint_comments_scanned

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
_REASON_RE = re.compile(
    r"(?:--|\(|;|,|\s)\s*\breason\s*[:=]\s*([^)]+?)(?:\)|$)",
    re.IGNORECASE,
)
_DASH_COMMENT_TAIL_RE = re.compile(r"--\s*(.+)$")
_MAYBE_SUPP_RE = re.compile(r"lh-doctor:|noqa", re.IGNORECASE)


def _extract_reason(comment_body: str, end_pos: int) -> str | None:
    tail = comment_body[end_pos:].strip()
    if not tail:
        return None
    m = _REASON_RE.search(tail)
    if m and m.group(1).strip():
        return m.group(1).strip()
    m2 = _DASH_COMMENT_TAIL_RE.search(tail)
    if m2 and m2.group(1).strip():
        return m2.group(1).strip()
    return None


def _parse_rule_list(raw: str | None) -> set[str]:
    """Parse a comma/space-separated rule list into uppercase IDs or `{'*'}`."""
    if not raw or not raw.strip():
        return {"*"}
    tokens = [
        tok.strip().upper()
        for tok in re.split(r"[\s,]+", raw.strip())
        if tok.strip() and tok.strip().lower() != "reason"
    ]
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
    file_reasons: dict[str, str] = field(default_factory=dict)
    line_reasons: dict[int, dict[str, str]] = field(default_factory=dict)
    statement_reasons: dict[int, dict[str, str]] = field(default_factory=dict)
    after_semicolon_reasons: dict[int, dict[str, str]] = field(default_factory=dict)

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

    def get_reason(
        self,
        rule_id: str,
        diag_line: int,
        stmt_start_line: int,
        stmt_end_line: int | None = None,
    ) -> str | None:
        """Return documented suppression reason for a suppressed finding, if any."""
        rid = rule_id.upper()
        for bucket in (
            self.line_reasons.get(diag_line),
            self.statement_reasons.get(stmt_start_line),
            self.after_semicolon_reasons.get(stmt_end_line) if stmt_end_line is not None else None,
            self.file_reasons,
        ):
            if not bucket:
                continue
            if rid in bucket:
                return bucket[rid]
            if "*" in bucket:
                return bucket["*"]
        return None


def strip_non_hint_comments(sql: str) -> str:
    """Remove `--`, `#`, and `/* ... */` comments (keeping `/*+ ... */` hints and newlines)."""
    return strip_non_hint_comments_scanned(sql)


def _extract_directives(comment_body: str) -> list[tuple[str, set[str], str | None]]:
    """Extract ordered `(kind, rules, reason)` directives from a comment body."""
    found: list[tuple[str, set[str], str | None]] = []
    for match in _DISABLE_FILE_RE.finditer(comment_body):
        found.append(
            ("file", _parse_rule_list(match.group(1)), _extract_reason(comment_body, match.end()))
        )
    for match in _DISABLE_NEXT_LINE_RE.finditer(comment_body):
        found.append(
            (
                "next_line",
                _parse_rule_list(match.group(1)),
                _extract_reason(comment_body, match.end()),
            )
        )
    for match in _DISABLE_RE.finditer(comment_body):
        found.append(
            (
                "disable",
                _parse_rule_list(match.group(1)),
                _extract_reason(comment_body, match.end()),
            )
        )
    for match in _NOQA_RE.finditer(comment_body):
        found.append(
            (
                "disable",
                _parse_rule_list(match.group(1)),
                _extract_reason(comment_body, match.end()),
            )
        )
    return found


def parse_suppressions(content: str) -> SuppressionMap:
    """Parse `lh-doctor` and `noqa` suppression comments while ignoring string literals."""
    if not _MAYBE_SUPP_RE.search(content):
        return SuppressionMap()
    smap = SuppressionMap()
    pending_stmt: set[str] = set()
    pending_stmt_reasons: dict[str, str] = {}
    pending_next_line_stmt: set[str] = set()
    pending_next_line_reasons: dict[str, str] = {}

    in_single = False
    in_double = False
    in_backtick = False
    in_dollar = False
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
                    line_comments.append(("".join(block_buf), block_has_code_before, saw_semicolon))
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

            if in_dollar:
                has_code_on_line = True
                if ch == "$" and nxt == "$":
                    in_dollar = False
                    i += 2
                    continue
                i += 1
                continue

            if ch == "-" and nxt == "-":
                line_comments.append((line[i + 2 :], has_code_on_line, saw_semicolon))
                break

            if ch == "#" and nxt != "{":
                line_comments.append((line[i + 1 :], has_code_on_line, saw_semicolon))
                break

            if ch == "/" and nxt == "*":
                block_has_code_before = has_code_on_line
                end_idx = line.find("*/", i + 2)
                if end_idx == -1:
                    in_block = True
                    block_buf = [line[i + 2 :]]
                    i = n
                else:
                    line_comments.append((line[i + 2 : end_idx], has_code_on_line, saw_semicolon))
                    i = end_idx + 2
                continue

            if ch == "$" and nxt == "$":
                has_code_on_line = True
                in_dollar = True
                i += 2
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
                if pending_stmt_reasons:
                    smap.statement_reasons.setdefault(line_no, {}).update(pending_stmt_reasons)
                    smap.line_reasons.setdefault(line_no, {}).update(pending_stmt_reasons)
                    pending_stmt_reasons.clear()
                pending_stmt.clear()
            if pending_next_line_stmt:
                smap.statement_disabled.setdefault(line_no, set()).update(pending_next_line_stmt)
                if pending_next_line_reasons:
                    smap.statement_reasons.setdefault(line_no, {}).update(pending_next_line_reasons)
                    pending_next_line_reasons.clear()
                pending_next_line_stmt.clear()

        for body, code_before, after_semi in line_comments:
            for kind, rules, reason in _extract_directives(body):
                if kind == "file":
                    smap.file_disabled.update(rules)
                    if reason:
                        for r in rules:
                            smap.file_reasons[r] = reason
                elif kind == "next_line":
                    smap.line_disabled.setdefault(line_no + 1, set()).update(rules)
                    pending_next_line_stmt.update(rules)
                    if reason:
                        target_r = smap.line_reasons.setdefault(line_no + 1, {})
                        for r in rules:
                            target_r[r] = reason
                            pending_next_line_reasons[r] = reason
                elif after_semi:
                    smap.line_disabled.setdefault(line_no, set()).update(rules)
                    smap.after_semicolon_disabled.setdefault(line_no, set()).update(rules)
                    if reason:
                        r_line = smap.line_reasons.setdefault(line_no, {})
                        r_after = smap.after_semicolon_reasons.setdefault(line_no, {})
                        for r in rules:
                            r_line[r] = reason
                            r_after[r] = reason
                elif code_before or has_code_on_line:
                    smap.line_disabled.setdefault(line_no, set()).update(rules)
                    if reason:
                        r_line = smap.line_reasons.setdefault(line_no, {})
                        for r in rules:
                            r_line[r] = reason
                else:
                    pending_stmt.update(rules)
                    if reason:
                        for r in rules:
                            pending_stmt_reasons[r] = reason

    return smap
