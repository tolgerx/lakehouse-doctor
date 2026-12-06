"""Inline suppression comment parser (`lh-doctor: disable` / `noqa`)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

from .sql_scanner import iter_sql_segments, strip_non_hint_comments_scanned

_RULE_TOKEN = r"(?:(?!reason\s*[:=])[A-Za-z0-9_]+|\*)"
_SPACE_SEPARATED_RULE_ID = r"(?:[A-Za-z_][A-Za-z0-9_]*\d\b|ALL\b|\*)"
_RULE_LIST = rf"({_RULE_TOKEN}(?:\s*,\s*{_RULE_TOKEN}|\s+{_SPACE_SEPARATED_RULE_ID})*)"
_RULE_SEPARATOR_RE = re.compile(r"[\s,]+")
_DISABLE_FILE_RE = re.compile(
    rf"lh-doctor:\s*disable-file\b(?:\s*=\s*{_RULE_LIST})?",
    re.IGNORECASE,
)
_DISABLE_NEXT_LINE_RE = re.compile(
    rf"lh-doctor:\s*disable-next-line\b(?:\s*=\s*{_RULE_LIST})?",
    re.IGNORECASE,
)
_DISABLE_RE = re.compile(
    rf"lh-doctor:\s*disable\b(?!-file\b|-next-line\b)(?:\s*=\s*{_RULE_LIST})?",
    re.IGNORECASE,
)
_NOQA_RE = re.compile(
    rf"\bnoqa\b(?:\s*[:=]\s*{_RULE_LIST})?",
    re.IGNORECASE,
)
_REASON_RE = re.compile(
    r"(?:^|--|\(|;|,|\s)\s*\breason\s*[:=]\s*([^)]+?)(?:\)|$)",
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
    tokens = set(_RULE_SEPARATOR_RE.split(raw.upper()))
    if "ALL" in tokens or "*" in tokens:
        return {"*"}
    return tokens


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


def _suppression_lines(
    content: str,
) -> Iterator[tuple[int, bool, list[tuple[str, bool, bool]]]]:
    line_no = 1
    has_code = saw_semicolon = False
    comments: list[tuple[str, bool, bool]] = []
    for kind, start, end in iter_sql_segments(content, templates=True):
        if kind in {"line_comment", "block_comment", "hint", "jinja_comment"}:
            if kind != "jinja_comment":
                if kind == "line_comment":
                    body = content[start + (1 if content[start] == "#" else 2) : end]
                else:
                    body = content[start + 2 : end].removesuffix("*/")
                if _MAYBE_SUPP_RE.search(body):
                    comments.append((body, has_code, saw_semicolon))
            newlines = content.count("\n", start, end)
            if newlines:
                yield line_no, has_code, comments
                line_no += newlines
                has_code = saw_semicolon = False
                comments = []
            continue

        pieces = content[start:end].split("\n")
        for idx, piece in enumerate(pieces):
            if idx:
                yield line_no, has_code, comments
                line_no += 1
                has_code = saw_semicolon = False
                comments = []
            token = piece.rstrip() if kind == "code" else piece
            if token:
                has_code = True
                saw_semicolon = kind == "code" and token.endswith(";")

    yield line_no, has_code, comments


def parse_suppressions(content: str) -> SuppressionMap:
    """Parse `lh-doctor` and `noqa` suppression comments while ignoring string literals."""
    if not _MAYBE_SUPP_RE.search(content):
        return SuppressionMap()
    smap = SuppressionMap()
    pending_stmt: set[str] = set()
    pending_stmt_reasons: dict[str, str] = {}
    pending_next_line_stmt: set[str] = set()
    pending_next_line_reasons: dict[str, str] = {}

    for line_no, has_code_on_line, line_comments in _suppression_lines(content):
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
