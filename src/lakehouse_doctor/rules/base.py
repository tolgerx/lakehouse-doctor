"""Base interfaces and runner for SQL static audit rules."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..models import Catalog, Diagnostic, ParsedStatement, Severity
from ..parser import find_line_in_statement as find_line_in_statement

if TYPE_CHECKING:
    from ..config import DoctorConfig


@dataclass(frozen=True, slots=True)
class RuleSpec:
    """Metadata describing an audit rule (used for CLI docs and SARIF output)."""

    rule_id: str
    severity: Severity
    title: str
    description: str


class AuditRule(ABC):
    """Abstract base class for DDL and DML audit rules."""

    spec: RuleSpec

    @abstractmethod
    def check(
        self,
        stmt: ParsedStatement,
        catalog: Catalog,
        config: DoctorConfig | None = None,
    ) -> list[Diagnostic]:
        """Inspect a parsed SQL statement and return any diagnostics."""


def make_diagnostic(
    spec: RuleSpec,
    stmt: ParsedStatement,
    line: int,
    message: str,
    suggestion: str,
    sql_snippet: str = "",
) -> Diagnostic:
    """Create a `Diagnostic` instance from a rule spec."""
    if not sql_snippet:
        lines = stmt.get_lines()
        idx = max(0, min(line - stmt.start_line, len(lines) - 1))
        sql_snippet = lines[idx].strip() if lines else ""
    return Diagnostic(
        rule_id=spec.rule_id,
        severity=spec.severity,
        title=spec.title,
        message=message,
        suggestion=suggestion,
        file_path=stmt.file_path,
        line=line,
        sql_snippet=sql_snippet,
        baseline_context=(
            stmt.default_catalog or "",
            stmt.default_database or "",
            stmt.sanitized_sql or stmt.sql,
        ),
    )
